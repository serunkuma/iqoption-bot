"""CLI for v6 trained dataset/package workflow on the v4 playbook."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from engines.market.schedule import TradingSchedule
from engines.signal.event_driven.playbook_v4 import (
    DEFAULT_DISCOVERY_END_DAY,
    DEFAULT_SYNTH_VALIDATION_DAYS,
    load_bundle,
)
from engines.signal.v6.package import verify_v6_trained_package
from engines.signal.v6.training import (
    build_v6_training_dataset,
    evaluate_v6_package_rows,
    read_v6_training_rows,
    train_v6_package,
)

ROOT = Path(__file__).resolve().parents[2]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools signal_v6",
        description=(
            "Build datasets, train/evaluate native v6 trained packages, and "
            "verify packages for the shared Signal Engine v6 on v4 candidates."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_dataset = sub.add_parser("dataset", help="Build v6 trained candidate dataset")
    p_dataset.add_argument("--asset", required=True)
    p_dataset.add_argument("--bundle-dir", default="config/playbooks/v4")
    p_dataset.add_argument("--settings", default="settings.json")
    p_dataset.add_argument("--tick-root", default="data/ticks")
    p_dataset.add_argument("--history-root", default="data/history/assets")
    p_dataset.add_argument("--out", default="")
    p_dataset.add_argument("--payout-rate", type=float, default=None)
    p_dataset.add_argument("--discovery-end-day", default=DEFAULT_DISCOVERY_END_DAY)
    p_dataset.add_argument(
        "--synth-validation-days",
        default=",".join(DEFAULT_SYNTH_VALIDATION_DAYS),
    )
    p_dataset.add_argument("--live-days", default="")

    p_train = sub.add_parser("train", help="Train a native v6 trained package")
    p_train.add_argument("--asset", required=True)
    p_train.add_argument("--dataset", required=True)
    p_train.add_argument("--bundle-dir", default="config/playbooks/v4")
    p_train.add_argument("--out", default="")
    p_train.add_argument("--write", action="store_true")
    p_train.add_argument("--min-probability", type=float, default=0.0)
    p_train.add_argument("--payout-rate", type=float, default=None)
    p_train.add_argument(
        "--promotion-scope", choices=("paper", "demo", "live"), default="paper"
    )
    p_train.add_argument("--min-discovery-decisive", type=int, default=30)
    p_train.add_argument("--min-synth-decisive", type=int, default=20)
    p_train.add_argument("--min-live-decisive", type=int, default=100)
    p_train.add_argument("--min-live-days", type=int, default=2)
    p_train.add_argument("--random-state", type=int, default=42)

    p_eval = sub.add_parser("evaluate", help="Evaluate a package on a dataset")
    p_eval.add_argument("--asset", required=True)
    p_eval.add_argument("--dataset", required=True)
    p_eval.add_argument("--package", required=True)
    p_eval.add_argument("--bundle-dir", default="config/playbooks/v4")

    p_verify = sub.add_parser("verify-package", help="Verify a v6 trained package")
    p_verify.add_argument("--asset", required=True)
    p_verify.add_argument("--package", required=True)
    p_verify.add_argument("--bundle-dir", default="config/playbooks/v4")

    return parser


def _resolve(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def _csv(value: str) -> Optional[Sequence[str]]:
    parts = [part.strip() for part in str(value or "").split(",") if part.strip()]
    return parts or None


def _schedules_from_settings(path: Path) -> Dict[str, Any]:
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    schedules: Dict[str, Any] = {}
    for lane in settings.get("lanes") or []:
        if not isinstance(lane, dict):
            continue
        symbol = str(lane.get("symbol") or "")
        raw = lane.get("schedule")
        if symbol and isinstance(raw, dict):
            try:
                schedules[symbol] = TradingSchedule.from_mapping(raw)
            except (TypeError, ValueError):
                pass
    return schedules


def _cmd_dataset(args) -> int:
    settings_path = _resolve(args.settings)
    bundle_dir = _resolve(args.bundle_dir)
    out = (
        _resolve(args.out)
        if args.out
        else ROOT / "data" / "event_datasets" / args.asset / "v6_trained.jsonl"
    )
    meta = build_v6_training_dataset(
        asset=args.asset,
        bundle_dir=bundle_dir,
        settings_path=settings_path,
        tick_root=_resolve(args.tick_root),
        history_root=_resolve(args.history_root),
        schedules=_schedules_from_settings(settings_path),
        payout_rate=args.payout_rate,
        output_path=out,
        discovery_end_day=args.discovery_end_day,
        synth_validation_days=_csv(args.synth_validation_days)
        or list(DEFAULT_SYNTH_VALIDATION_DAYS),
        live_days=_csv(args.live_days),
    )
    print(json.dumps(meta, indent=2, sort_keys=True))
    return 0


def _cmd_train(args) -> int:
    bundle_dir = _resolve(args.bundle_dir)
    bundle = load_bundle(bundle_dir)
    rows = read_v6_training_rows(_resolve(args.dataset))
    out = (
        _resolve(args.out)
        if args.out
        else ROOT / "data" / "models" / args.asset / "v6_trained.json"
    )
    result = train_v6_package(
        asset=args.asset,
        rows=rows,
        bundle=bundle,
        bundle_dir=bundle_dir,
        output_path=out,
        write=bool(args.write),
        min_probability=float(args.min_probability),
        payout_rate=args.payout_rate,
        promotion_scope=args.promotion_scope,
        random_state=int(args.random_state),
        min_discovery_decisive=int(args.min_discovery_decisive),
        min_synth_decisive=int(args.min_synth_decisive),
        min_live_decisive=int(args.min_live_decisive),
        min_live_days=int(args.min_live_days),
    )
    print(
        json.dumps(
            {
                "asset": result["asset"],
                "package_id": result["package_id"],
                "output_path": result["output_path"],
                "written": result["written"],
                "feature_count": result["feature_count"],
                "family_ids": result["family_ids"],
                "evidence_status": result["evidence_status"],
                "production_ready": result["production_ready"],
                "promotion_scope": result["promotion_scope"],
                "gates": result["gates"],
                "metrics": result["metrics"],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _cmd_eval(args) -> int:
    asset = str(args.asset)
    bundle = load_bundle(_resolve(args.bundle_dir))
    from engines.signal.v6.package import load_v6_trained_package

    package = load_v6_trained_package(
        _resolve(args.package), expected_asset=asset, bundle=bundle
    )
    rows = read_v6_training_rows(_resolve(args.dataset))
    result = evaluate_v6_package_rows(asset, rows, bundle, package)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _cmd_verify(args) -> int:
    result = verify_v6_trained_package(
        _resolve(args.package),
        expected_asset=args.asset,
        bundle_dir=_resolve(args.bundle_dir),
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 2


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "dataset":
        return _cmd_dataset(args)
    if args.command == "train":
        return _cmd_train(args)
    if args.command == "evaluate":
        return _cmd_eval(args)
    if args.command == "verify-package":
        return _cmd_verify(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
