"""CLI for the V6 event dataset and v3 playbook/scorecard bundle."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from engines.signal.event_driven.playbook_v3 import (
    DEFAULT_EV_BANDS,
    build_playbook_v3,
    evaluate_playbook,
    load_bundle,
    load_events,
    verify_bundle,
)
from engines.signal.event_driven.v6_event_dataset import build_event_dataset

ROOT = Path(__file__).resolve().parents[2]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools playbook_v3",
        description=(
            "Build the V6 event-level dataset and v3 outcome-first playbook/scorecard "
            "bundle; verify and explain frozen bundles."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_dataset = sub.add_parser("dataset", help="Build the V6 event-level dataset")
    p_dataset.add_argument("--ledger-root", default="data/event_ledger")
    p_dataset.add_argument("--tick-root", default="data/ticks")
    p_dataset.add_argument("--runs-root", default="data/runs")
    p_dataset.add_argument("--payout-root", default="data/payouts")
    p_dataset.add_argument("--model-root", default="data/models")
    p_dataset.add_argument("--output", default="data/event_datasets/_v6/event_level.jsonl")
    p_dataset.add_argument("--report", default="data/analysis/v6/event_dataset_report.json")
    p_dataset.add_argument("--latency-seconds", type=float, default=0.3)
    p_dataset.add_argument("--max-tick-gap-seconds", type=float, default=2.0)
    p_dataset.add_argument("--validation-day", default=None)
    p_dataset.add_argument(
        "--include-without-context-card",
        action="store_true",
        help="Include candidate rows lacking context_card (features mostly missing).",
    )

    p_build = sub.add_parser("build", help="Build/freeze the v3 playbook + scorecard bundle")
    p_build.add_argument("--dataset", default="data/event_datasets/_v6/event_level.jsonl")
    p_build.add_argument("--bundle-dir", default="config/playbooks/v3")
    p_build.add_argument("--report-dir", default="data/analysis/v6")
    p_build.add_argument("--min-support", type=int, default=60)
    p_build.add_argument("--min-blocks", type=int, default=2)
    p_build.add_argument("--min-validation-events", type=int, default=100)
    p_build.add_argument("--min-selected-validation-events", type=int, default=50)

    p_verify = sub.add_parser("verify", help="Verify v3 bundle hashes and schema")
    p_verify.add_argument("--bundle-dir", default="config/playbooks/v3")

    p_explain = sub.add_parser("explain", help="Score one recorded arm through a v3 bundle")
    p_explain.add_argument("--bundle-dir", default="config/playbooks/v3")
    p_explain.add_argument("--dataset", default="data/event_datasets/_v6/event_level.jsonl")
    p_explain.add_argument("--event-index", type=int, default=0)
    p_explain.add_argument("--arm-index", type=int, default=0)
    p_explain.add_argument("--payout", type=float, default=None)
    p_explain.add_argument(
        "--require-evidence",
        action="store_true",
        help="Deny admission unless the bundle holds positive holdout evidence.",
    )

    p_replay = sub.add_parser(
        "replay",
        help="Build the all-live + all-synthetic V6 stub tick replay dataset",
    )
    p_replay.add_argument(
        "--output", default="data/event_datasets/_v6_stub"
    )
    p_replay.add_argument("--workers", type=int, default=0)
    p_replay.add_argument(
        "--sources",
        default="live,synthetic_5s",
        help="Comma-separated provenance sources: live,synthetic_5s",
    )
    p_replay.add_argument(
        "--assets",
        default="",
        help="Optional comma-separated active asset subset (for smoke tests).",
    )
    p_replay.add_argument(
        "--no-auxiliary",
        action="store_true",
        help="Exclude auxiliary discovery assets (DXY, USSPX500_N).",
    )
    p_replay.add_argument("--freshness-seconds", type=float, default=2.0)
    p_replay.add_argument("--cadence-seconds", type=float, default=60.0)
    p_replay.add_argument("--no-hashes", action="store_true")
    p_replay.add_argument("--no-schedule", action="store_true")

    p_sim = sub.add_parser(
        "simulate",
        help="Benchmark frozen v3 and build/evaluate V6 stub candidate bundles",
    )
    p_sim.add_argument(
        "--replay-dir", default="data/event_datasets/_v6_stub"
    )
    p_sim.add_argument(
        "--report-dir", default="data/analysis/v6/simulation"
    )
    p_sim.add_argument(
        "--variants", default="A,B", help="Comma-separated variants: A,B"
    )
    p_sim.add_argument(
        "--bundle-root", default="config/playbooks"
    )
    p_sim.add_argument(
        "--skip-frozen", action="store_true"
    )
    p_sim.add_argument(
        "--skip-variants", action="store_true"
    )
    p_sim.add_argument("--bootstrap-reps", type=int, default=200)
    return parser


def _resolve(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def _cmd_dataset(args) -> int:
    report = build_event_dataset(
        ledger_root=_resolve(args.ledger_root),
        tick_root=_resolve(args.tick_root),
        runs_root=_resolve(args.runs_root),
        payout_root=_resolve(args.payout_root),
        model_root=_resolve(args.model_root),
        output_path=_resolve(args.output),
        report_path=_resolve(args.report),
        latency_seconds=float(args.latency_seconds),
        max_tick_gap_seconds=float(args.max_tick_gap_seconds),
        validation_day=args.validation_day,
        require_context_card=not bool(args.include_without_context_card),
    )
    print(json.dumps(
        {
            "dataset": report["dataset_path"],
            "rows": report["dataset_rows"],
            "totals": report["totals"],
            "split": report["split"],
            "label_fidelity": {
                "proxy_mismatch_rate": report["label_fidelity"].get("proxy_mismatch_rate"),
                "proxy_comparisons": report["label_fidelity"].get("proxy_comparisons"),
                "broker_entry_expiry_mismatch": (
                    report["label_fidelity"]
                    .get("variants", {})
                    .get("broker_entry_broker_expiry", {})
                    .get("mismatch_rate")
                ),
            },
        },
        indent=2,
        sort_keys=True,
    ))
    return 0


def _cmd_build(args) -> int:
    summary = build_playbook_v3(
        dataset_path=_resolve(args.dataset),
        bundle_dir=_resolve(args.bundle_dir),
        report_dir=_resolve(args.report_dir),
        min_support=int(args.min_support),
        min_blocks=int(args.min_blocks),
        min_validation_events=int(args.min_validation_events),
        min_selected_validation_events=int(args.min_selected_validation_events),
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def _cmd_verify(args) -> int:
    result = verify_bundle(_resolve(args.bundle_dir))
    print(json.dumps({k: v for k, v in result.items() if k != "manifest"}, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 2


def _cmd_explain(args) -> int:
    bundle = load_bundle(_resolve(args.bundle_dir))
    events = load_events(_resolve(args.dataset))
    if not events:
        print("dataset is empty", file=sys.stderr)
        return 2
    if args.event_index < 0 or args.event_index >= len(events):
        print("event index out of range", file=sys.stderr)
        return 2
    event = events[args.event_index]
    arms = event.get("arms") or []
    if args.arm_index < 0 or args.arm_index >= len(arms):
        print("arm index out of range", file=sys.stderr)
        return 2
    arm = arms[args.arm_index]
    payout = float(args.payout if args.payout is not None else arm.get("payout_rate") or 0.86)
    manifest = bundle["manifest"]
    result = evaluate_playbook(
        bundle["playbook"],
        bundle["scorecard"],
        bundle["bands"].get("bands") or DEFAULT_EV_BANDS,
        arm.get("features") or {},
        payout,
        require_production_evidence=bool(args.require_evidence),
        evidence_status=manifest.get("evidence_status"),
    )
    output = {
        "bundle": manifest.get("bundle_id"),
        "schema_version": manifest.get("schema_version"),
        "evidence_status": manifest.get("evidence_status"),
        "production_ready": manifest.get("production_ready"),
        "asset": event.get("asset"),
        "event_group_id": event.get("event_group_id"),
        "arm": {
            "candidate_id": arm.get("candidate_id"),
            "reading": arm.get("reading"),
            "direction": arm.get("direction"),
            "trigger_level": arm.get("trigger_level"),
            "family_id": arm.get("family_id"),
            "payout_rate": payout,
            "recorded_outcome": arm.get("outcome"),
            "recorded_label_source": arm.get("label_source"),
        },
        "evaluation": result,
    }
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


def _settings_lane_context(root: Path):
    """Load lane metadata, payout rates, and schedule objects from settings."""

    from engines.signal.event_driven.v6_event_dataset import load_payout_rates
    from engines.signal.event_driven.v6_tick_replay import (
        resolve_schedule_and_min_tick,
    )
    from engines.market.schedule import TradingSchedule

    settings = json.loads((root / "settings.json").read_text(encoding="utf-8"))
    lanes = settings.get("lanes") or []
    metadata = resolve_schedule_and_min_tick(lanes)
    schedules: Dict[str, Any] = {}
    for lane in lanes:
        symbol = str(lane.get("symbol") or "")
        raw = lane.get("schedule")
        if symbol and isinstance(raw, dict):
            try:
                schedules[symbol] = TradingSchedule.from_mapping(raw)
            except (TypeError, ValueError):
                pass
    payouts = load_payout_rates(
        root / "data" / "payouts", root / "data" / "models"
    )
    return metadata, schedules, payouts, settings


def _cmd_replay(args) -> int:
    from engines.signal.event_driven.v6_tick_replay import (
        ACTIVE_CATALOG_SYMBOLS,
        AUXILIARY_SYMBOLS,
        LIVE_PROVENANCE,
        SYNTHETIC_PROVENANCE,
        ReplayPolicy,
        build_replay_dataset,
        resolve_schedule_and_min_tick,
    )

    root = ROOT
    metadata, schedules, payouts, _settings = _settings_lane_context(root)
    if args.no_schedule:
        schedules = {}
    active_symbols = list(ACTIVE_CATALOG_SYMBOLS)
    if args.assets:
        requested = [part.strip() for part in str(args.assets).split(",") if part.strip()]
        active_symbols = [s for s in active_symbols if s in requested]
        # Allow auxiliary symbols in smoke tests too.
        aux_subset = [s for s in AUXILIARY_SYMBOLS if s in requested]
    else:
        aux_subset = list(AUXILIARY_SYMBOLS)
    sources: list[str] = []
    for token in str(args.sources).split(","):
        token = token.strip()
        if token in ("live", LIVE_PROVENANCE):
            sources.append(LIVE_PROVENANCE)
        elif token in ("synthetic", "synthetic_5s", SYNTHETIC_PROVENANCE):
            sources.append(SYNTHETIC_PROVENANCE)
    if not sources:
        sources = [LIVE_PROVENANCE, SYNTHETIC_PROVENANCE]
    workers = int(args.workers or min(8, os.cpu_count() or 1))
    policy = ReplayPolicy(
        cadence_seconds=float(args.cadence_seconds),
        freshness_seconds=float(args.freshness_seconds),
    )
    manifest = build_replay_dataset(
        output_dir=_resolve(args.output),
        tick_root=root / "data" / "ticks",
        history_root=root / "data" / "history" / "assets",
        active_symbols=active_symbols,
        auxiliary_symbols=aux_subset,
        lane_metadata=metadata,
        schedules=schedules,
        payout_rates=payouts,
        policy=policy,
        sources=sources,
        include_auxiliary=not bool(args.no_auxiliary) and bool(aux_subset),
        compute_hashes=not bool(args.no_hashes),
        workers=workers,
    )
    print(
        json.dumps(
            {
                "output_dir": manifest.get("output_dir"),
                "sources": manifest.get("sources"),
                "totals": manifest.get("totals"),
                "segments": len(manifest.get("segments") or []),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _compact_variant_summary(result: dict) -> dict:
    manifest = result.get("manifest") or {}
    validation = result.get("validation") or {}
    return {
        "variant": result.get("variant"),
        "bundle_dir": result.get("bundle_dir"),
        "bundle_id": manifest.get("bundle_id"),
        "evidence_status": result.get("evidence_status"),
        "production_ready": result.get("production_ready"),
        "gates": result.get("gates"),
        "counts": manifest.get("counts"),
        "selected_axes": [
            {
                "axis": item.get("axis"),
                "feature": item.get("feature"),
                "auc": item.get("auc"),
                "effect_size": item.get("effect_size"),
                "q_value": item.get("q_value"),
                "max_points": item.get("max_points"),
                "same_sign_assets": item.get("same_sign_assets"),
                "considered_assets": item.get("considered_assets"),
                "same_sign_blocks": item.get("same_sign_blocks"),
                "considered_blocks": item.get("considered_blocks"),
            }
            for item in result.get("selected_axes") or []
        ],
        "validation": {
            "events_total": validation.get("events_total"),
            "complete_events": validation.get("complete_events"),
            "selected_events": validation.get("selected_events"),
            "selection_rate": validation.get("selection_rate"),
            "band_counts": validation.get("band_counts"),
            "base_arms": validation.get("base_arms"),
            "selected_per_event": validation.get("selected_per_event"),
            "baselines": validation.get("baselines"),
            "macro": validation.get("macro"),
        },
    }


def _frozen_compact(payload: dict) -> dict:
    views = payload.get("views") or {}
    compact_views = {}
    for name, view in views.items():
        if not view:
            compact_views[name] = view
            continue
        compact_views[name] = {
            "events_total": view.get("events_total"),
            "complete_events": view.get("complete_events"),
            "selected_events": view.get("selected_events"),
            "selection_rate": view.get("selection_rate"),
            "base_arms": view.get("base_arms"),
            "selected_per_event": view.get("selected_per_event"),
            "baselines": view.get("baselines"),
            "macro": view.get("macro"),
            "by_asset": view.get("by_asset"),
        }
    return {
        "bundle_id": payload.get("bundle_id"),
        "evidence_status": payload.get("evidence_status"),
        "production_ready": payload.get("production_ready"),
        "views": compact_views,
        "provenance_day_active": payload.get("provenance_day_active"),
    }


def _cmd_simulate(args) -> int:
    from engines.signal.event_driven.playbook_v3 import load_bundle
    from engines.signal.event_driven.v6_simulation import (
        SimulationPolicy,
        build_stub_variant_bundle,
        evaluate_frozen_v3,
    )
    from engines.signal.event_driven.v6_tick_replay import load_replay_frame

    replay_dir = _resolve(args.replay_dir)
    report_dir = _resolve(args.report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    policy = SimulationPolicy(bootstrap_reps=int(args.bootstrap_reps))
    df = load_replay_frame(replay_dir)
    if len(df) == 0:
        print(f"replay dataset is empty: {replay_dir}", file=sys.stderr)
        return 2
    summary: Dict[str, Any] = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "replay_dir": str(replay_dir),
        "replay_rows": int(len(df)),
        "replay_assets": sorted(str(v) for v in df["asset"].dropna().unique()),
        "policy": policy.to_dict(),
        "frozen_v3": None,
        "variants": {},
    }
    source_dataset = {
        "replay_dir": str(replay_dir),
        "replay_rows": int(len(df)),
        "provenance_counts": {
            str(k): int(v) for k, v in df["provenance"].value_counts().items()
        },
    }
    if not args.skip_frozen:
        frozen_path = _resolve(args.bundle_root) / "v3"
        bundle = load_bundle(frozen_path)
        frozen_payload = evaluate_frozen_v3(
            df,
            bundle=bundle,
            policy=policy,
            report_dir=report_dir,
        )
        summary["frozen_v3"] = _frozen_compact(frozen_payload)
    if not args.skip_variants:
        wanted = [
            part.strip().upper()
            for part in str(args.variants).split(",")
            if part.strip()
        ]
        mapping = {
            "A": "v3_stub_synthetic",
            "B": "v3_stub_allpre",
        }
        for variant in wanted:
            if variant not in mapping:
                continue
            bundle_dir = _resolve(args.bundle_root) / mapping[variant]
            variant_report_dir = report_dir / f"variant_{variant}"
            result = build_stub_variant_bundle(
                df,
                variant=variant,
                bundle_dir=bundle_dir,
                report_dir=variant_report_dir,
                policy=policy,
                source_dataset=source_dataset,
            )
            summary["variants"][variant] = _compact_variant_summary(result)
    summary_path = report_dir / "simulation_summary.json"
    tmp = summary_path.with_name(summary_path.name + ".tmp")
    tmp.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, summary_path)
    lines = [
        "# V6 All-Data Stub Simulation Summary",
        "",
        f"- Replay: `{replay_dir}` ({len(df)} arm rows)",
        f"- Assets: {len(summary['replay_assets'])}",
        "",
    ]
    if summary.get("frozen_v3"):
        lines.extend(["## Frozen v3 benchmark", ""])
        for name, view in summary["frozen_v3"]["views"].items():
            if not view or not view.get("events_total"):
                continue
            base = view.get("base_arms") or {}
            sel = view.get("selected_per_event") or {}
            lines.append(
                f"- **{name}**: complete={view.get('complete_events')}, "
                f"AUC={base.get('auc')}, baseEV={base.get('ev_mean')}, "
                f"selected={sel.get('events')} EV={sel.get('ev_mean')} "
                f"CI=[{sel.get('ev_lower')}, {sel.get('ev_upper')}]"
            )
        lines.append("")
    for variant, data in summary.get("variants", {}).items():
        val = data["validation"]
        base = val.get("base_arms") or {}
        sel = val.get("selected_per_event") or {}
        lines.extend(
            [
                f"## Variant {variant} — `{data['bundle_id']}`",
                "",
                f"- Evidence: `{data['evidence_status']}`, production_ready={data['production_ready']}",
                f"- Gates: `{json.dumps(data['gates'], sort_keys=True)}`",
                f"- Validation: events={val.get('complete_events')}, AUC={base.get('auc')}, baseEV={base.get('ev_mean')}",
                f"- Selected: {sel.get('events')} events, win_rate={sel.get('win_rate')}, EV={sel.get('ev_mean')} CI=[{sel.get('ev_lower')}, {sel.get('ev_upper')}]",
                f"- Macro: `{json.dumps((val.get('macro') or {}).get('sufficient'), sort_keys=True)}`",
                "",
            ]
        )
    (report_dir / "simulation_summary.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    print(json.dumps({"report_dir": str(report_dir), "summary": str(summary_path)}, indent=2))
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "dataset":
        return _cmd_dataset(args)
    if args.command == "build":
        return _cmd_build(args)
    if args.command == "verify":
        return _cmd_verify(args)
    if args.command == "explain":
        return _cmd_explain(args)
    if args.command == "replay":
        return _cmd_replay(args)
    if args.command == "simulate":
        return _cmd_simulate(args)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
