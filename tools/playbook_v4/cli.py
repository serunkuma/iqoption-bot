"""CLI for the V4 price-only playbook and scorecard bundle."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from engines.market.schedule import TradingSchedule
from engines.signal.event_driven.playbook_v4 import (
    DEFAULT_ASSET,
    DEFAULT_BOOTSTRAP_BLOCK_SECONDS,
    DEFAULT_BOOTSTRAP_REPS,
    DEFAULT_BUNDLE_DIR,
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_DISCOVERY_END_DAY,
    DEFAULT_FEATURE,
    DEFAULT_QUIET_SECONDS,
    DEFAULT_REPORT_DIR,
    DEFAULT_SEARCH_FAMILY_SIZE,
    DEFAULT_SYNTH_VALIDATION_DAYS,
    DEFAULT_THRESHOLD_QUANTILE,
    build_playbook_v4,
    explain_bundle_candidate,
    load_bundle,
    simulate_bundle_from_settings,
    verify_bundle,
)

ROOT = Path(__file__).resolve().parents[2]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools playbook_v4",
        description=(
            "Build, verify, explain, and replay the V4 price-only asset-specific "
            "playbook + scorecard bundle (60s Blitz, 5s price bars)."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Build/freeze the v4 price-only bundle")
    p_build.add_argument("--bundle-dir", default=DEFAULT_BUNDLE_DIR)
    p_build.add_argument("--report-dir", default=DEFAULT_REPORT_DIR)
    p_build.add_argument("--settings", default="settings.json")
    p_build.add_argument("--tick-root", default="data/ticks")
    p_build.add_argument("--history-root", default="data/history/assets")
    p_build.add_argument(
        "--asset",
        default="",
        help="Build only this one asset (default: all settings lanes)",
    )
    p_build.add_argument(
        "--assets",
        default="",
        help="Comma-separated asset symbols (default: all settings lanes)",
    )
    p_build.add_argument(
        "--single-family",
        action="store_true",
        help="Build one legacy-family setup using --feature/--threshold-quantile instead of the multi-family preset",
    )
    p_build.add_argument(
        "--feature",
        default=DEFAULT_FEATURE,
        help="Setup feature for --single-family mode",
    )
    p_build.add_argument(
        "--threshold-quantile",
        type=float,
        default=DEFAULT_THRESHOLD_QUANTILE,
        help="Threshold quantile for --single-family mode",
    )
    p_build.add_argument("--quiet-seconds", type=float, default=DEFAULT_QUIET_SECONDS)
    p_build.add_argument("--cooldown-seconds", type=float, default=DEFAULT_COOLDOWN_SECONDS)
    p_build.add_argument("--discovery-end-day", default=DEFAULT_DISCOVERY_END_DAY)
    p_build.add_argument(
        "--synth-validation-days",
        default=",".join(DEFAULT_SYNTH_VALIDATION_DAYS),
        help="Comma-separated synthetic validation UTC days",
    )
    p_build.add_argument(
        "--live-days",
        default="",
        help="Optional comma-separated live validation UTC days (default: all live days)",
    )
    p_build.add_argument("--min-discovery-events", type=int, default=50)
    p_build.add_argument("--min-synth-validation-events", type=int, default=40)
    p_build.add_argument("--min-live-validation-events", type=int, default=100)
    p_build.add_argument("--min-live-validation-days", type=int, default=2)
    p_build.add_argument(
        "--search-family-size",
        type=int,
        default=DEFAULT_SEARCH_FAMILY_SIZE,
        help="Number of research rules scanned, used for Bonferroni multiplicity audit",
    )
    p_build.add_argument("--payout-rate", type=float, default=None)
    p_build.add_argument("--bootstrap-reps", type=int, default=500)
    p_build.add_argument(
        "--bootstrap-block-seconds",
        type=float,
        default=DEFAULT_BOOTSTRAP_BLOCK_SECONDS,
    )

    p_verify = sub.add_parser("verify", help="Verify v4 bundle hashes and schema")
    p_verify.add_argument("--bundle-dir", default=DEFAULT_BUNDLE_DIR)

    p_explain = sub.add_parser("explain", help="Score a candidate through a v4 bundle")
    p_explain.add_argument("--bundle-dir", default=DEFAULT_BUNDLE_DIR)
    p_explain.add_argument(
        "--input",
        default="",
        help="Optional JSON file with family_id/features/state/payout_rate",
    )
    p_explain.add_argument(
        "--use-worked-example",
        action="store_true",
        help="Use the bundle examples/worked_example.json (default when --input is omitted)",
    )
    p_explain.add_argument(
        "--require-evidence",
        action="store_true",
        help="Deny admission unless the bundle holds production-ready holdout evidence",
    )

    p_sim = sub.add_parser(
        "simulate",
        help="Run exact 5s-bar/60s Blitz replay simulation for a frozen v4 bundle",
    )
    p_sim.add_argument("--bundle-dir", default=DEFAULT_BUNDLE_DIR)
    p_sim.add_argument("--report-dir", default=DEFAULT_REPORT_DIR)
    p_sim.add_argument("--settings", default="settings.json")
    p_sim.add_argument("--tick-root", default="data/ticks")
    p_sim.add_argument("--history-root", default="data/history/assets")
    p_sim.add_argument("--discovery-end-day", default=DEFAULT_DISCOVERY_END_DAY)
    p_sim.add_argument(
        "--synth-validation-days",
        default=",".join(DEFAULT_SYNTH_VALIDATION_DAYS),
    )
    p_sim.add_argument("--live-days", default="")
    p_sim.add_argument("--require-production-evidence", action="store_true")
    p_sim.add_argument("--bootstrap-reps", type=int, default=DEFAULT_BOOTSTRAP_REPS)
    p_sim.add_argument(
        "--bootstrap-block-seconds",
        type=float,
        default=DEFAULT_BOOTSTRAP_BLOCK_SECONDS,
    )
    return parser


def _resolve(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def _csv(value: str) -> Optional[Sequence[str]]:
    parts = [part.strip() for part in str(value or "").split(",") if part.strip()]
    return parts or None


def _schedules_from_settings(settings_path: Path) -> Dict[str, Any]:
    try:
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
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


def _cmd_build(args) -> int:
    settings_path = _resolve(args.settings)
    if args.asset and args.assets:
        print("--asset and --assets are mutually exclusive", file=sys.stderr)
        return 2
    if args.assets:
        selected_assets = _csv(args.assets)
    elif args.asset:
        selected_assets = [args.asset]
    else:
        selected_assets = None
    family_specs = None
    if getattr(args, "single_family", False):
        if not selected_assets or len(selected_assets) != 1:
            print(
                "--single-family requires exactly one --asset or one --assets symbol",
                file=sys.stderr,
            )
            return 2
        single_asset = str(selected_assets[0])
        family_specs = [
            {
                "family_id": f"v4-{single_asset.lower()}-fresh-overbought-fade",
                "asset": single_asset,
                "feature": args.feature,
                "operator": ">=",
                "side": "PUT",
                "quantile": float(args.threshold_quantile),
                "description": (
                    f"Fresh {args.feature} overbought setup at discovery "
                    f"q={float(args.threshold_quantile):.3f}; take PUT for 60s."
                ),
            }
        ]
    result = build_playbook_v4(
        bundle_dir=_resolve(args.bundle_dir),
        report_dir=_resolve(args.report_dir),
        settings_path=settings_path,
        tick_root=_resolve(args.tick_root),
        history_root=_resolve(args.history_root),
        assets=selected_assets,
        asset=None,
        feature=args.feature,
        threshold_quantile=float(args.threshold_quantile),
        quiet_seconds=float(args.quiet_seconds),
        cooldown_seconds=float(args.cooldown_seconds),
        discovery_end_day=args.discovery_end_day,
        synth_validation_days=_csv(args.synth_validation_days)
        or list(DEFAULT_SYNTH_VALIDATION_DAYS),
        live_days=_csv(args.live_days),
        min_discovery_events=int(args.min_discovery_events),
        min_synth_validation_events=int(args.min_synth_validation_events),
        min_live_validation_events=int(args.min_live_validation_events),
        min_live_validation_days=int(args.min_live_validation_days),
        search_family_size=int(args.search_family_size),
        payout_rate=args.payout_rate,
        bootstrap_reps=int(args.bootstrap_reps),
        bootstrap_block_seconds=float(args.bootstrap_block_seconds),
        schedules=_schedules_from_settings(settings_path),
        family_specs=family_specs,
    )
    summary = {
        "bundle_dir": result["bundle_dir"],
        "report_dir": result["report_dir"],
        "asset": result.get("asset"),
        "assets": result.get("assets"),
        "asset_layers": {
            symbol: {
                "evidence_status": item.get("evidence_status"),
                "production_ready": item.get("production_ready"),
                "watch_family_ids": item.get("watch_family_ids"),
                "family_count": len(item.get("family_ids") or []),
            }
            for symbol, item in (result.get("asset_layers") or {}).items()
        },
        "evidence_status": result["evidence_status"],
        "production_ready": result["production_ready"],
        "family_id": result["family_id"],
        "family_count": result.get("family_count"),
        "family_status": result["family_status"],
        "threshold": result["threshold"],
        "gates": result["gates"],
        "multiplicity": result["multiplicity"],
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _cmd_verify(args) -> int:
    result = verify_bundle(_resolve(args.bundle_dir))
    print(
        json.dumps(
            {key: value for key, value in result.items() if key != "manifest"},
            indent=2,
            sort_keys=True,
        )
    )
    return 0 if result.get("ok") else 2


def _cmd_explain(args) -> int:
    bundle_dir = _resolve(args.bundle_dir)
    bundle = load_bundle(bundle_dir)
    if args.input:
        payload = json.loads(_resolve(args.input).read_text(encoding="utf-8"))
    else:
        payload = (bundle.get("examples") or {}).get("worked_example") or {}
    if not payload:
        print("no candidate payload (missing input and worked example)", file=sys.stderr)
        return 2
    result = explain_bundle_candidate(
        bundle,
        payload,
        require_production_evidence=bool(args.require_evidence),
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _cmd_simulate(args) -> int:
    settings_path = _resolve(args.settings)
    result = simulate_bundle_from_settings(
        bundle_dir=_resolve(args.bundle_dir),
        report_dir=_resolve(args.report_dir),
        settings_path=settings_path,
        tick_root=_resolve(args.tick_root),
        history_root=_resolve(args.history_root),
        discovery_end_day=args.discovery_end_day,
        synth_validation_days=_csv(args.synth_validation_days)
        or list(DEFAULT_SYNTH_VALIDATION_DAYS),
        live_days=_csv(args.live_days),
        require_production_evidence=bool(args.require_production_evidence),
        bootstrap_reps=int(args.bootstrap_reps),
        bootstrap_block_seconds=float(args.bootstrap_block_seconds),
        schedules=_schedules_from_settings(settings_path),
    )
    print(
        json.dumps(
            {
                "bundle_dir": result["bundle_dir"],
                "report_dir": result["report_dir"],
                "asset": result.get("asset"),
                "assets": result.get("assets"),
                "evidence_status": result["evidence_status"],
                "production_ready": result["production_ready"],
                "family_id": result["family_id"],
                "family_ids": result.get("family_ids"),
                "multiple_testing": result["multiple_testing"],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "build":
        return _cmd_build(args)
    if args.command == "verify":
        return _cmd_verify(args)
    if args.command == "explain":
        return _cmd_explain(args)
    if args.command == "simulate":
        return _cmd_simulate(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
