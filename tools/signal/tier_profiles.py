"""Build conservative / balanced / aggressive risk profiles for trained packages.

The trained model package is never retrained or copied per tier. Each generated
profile pins only the tier's admission floors, condition-risk envelope, and
signal cooldown. Profile files are written to
``config/risk/{asset}/{conservative,balanced,aggressive}.json`` and evaluated
on the supplied dataset for the report.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from engines.risk.condition import (
    load_risk_profile,
    validate_condition_risk,
    validate_trained_admission,
    validate_trained_cooldown,
    validate_trained_tier,
)
from engines.signal.event_driven.session_eval import evaluate_package
from engines.signal.trained_tiers import (
    ADMISSION_TOLERANCE,
    build_all_trained_tier_profiles,
    payout_breakeven,
    profile_json,
)

ROOT = Path(__file__).resolve().parents[2]


def _resolve_path(value: str | Path, root: Path) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    if path.exists():
        return path.resolve()
    candidate = root / path
    return candidate.resolve()


def _read_json(path: Path) -> Mapping[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read JSON {path}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ValueError(f"JSON must be an object: {path}")
    return payload


def _relative_display(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


def resolve_trained_package(
    package_arg: str | Path,
    *,
    root: Path,
) -> Dict[str, Any]:
    """Resolve a manifest, artifact directory, or metadata file to package facts."""
    path = _resolve_path(package_arg, root)
    manifest_path: Optional[Path] = None
    manifest: Mapping[str, Any] = {}
    if path.is_dir():
        artifact_dir = path
    elif path.name == "metadata.json":
        artifact_dir = path.parent
    else:
        manifest_path = path
        manifest = _read_json(path)
        raw_artifact = manifest.get("artifact_path")
        if not isinstance(raw_artifact, str) or not raw_artifact.strip():
            raise ValueError(f"package manifest has no artifact_path: {path}")
        artifact_dir = _resolve_path(raw_artifact, root)
    metadata_path = artifact_dir / "metadata.json"
    metadata = _read_json(metadata_path)
    asset = str(
        manifest.get("asset")
        or metadata.get("asset")
        or (metadata.get("assets") or [""])[0]
        or ""
    ).strip()
    if not asset:
        raise ValueError(f"cannot determine package asset from {artifact_dir}")
    filter_meta = (
        metadata.get("filter") if isinstance(metadata.get("filter"), Mapping) else {}
    )
    raw_threshold = filter_meta.get("threshold")
    package_threshold = (
        float(raw_threshold) if raw_threshold is not None else None
    )
    raw_payout = (
        manifest.get("payout_rate")
        or metadata.get("payout_rate")
        or filter_meta.get("payout_rate")
    )
    payout_rate = float(raw_payout) if raw_payout is not None else None
    return {
        "manifest_path": manifest_path,
        "artifact_dir": artifact_dir,
        "metadata_path": metadata_path,
        "asset": asset,
        "version": str(
            manifest.get("version")
            or metadata.get("version")
            or artifact_dir.name
        ),
        "manifest": manifest,
        "metadata": metadata,
        "artifact_schema_version": metadata.get("artifact_schema_version")
        or manifest.get("artifact_schema_version"),
        "package_threshold": package_threshold,
        "payout_rate": payout_rate,
        "payout_floor_manifest": manifest.get("payout_floor")
        or manifest.get("payout_rate"),
    }


def _evaluation_rows(
    package: Mapping[str, Any],
    dataset: Path,
    *,
    asset: str,
    payout: float,
) -> Tuple[list[Dict[str, Any]], Dict[str, Any]]:
    payload = evaluate_package(
        Path(package["artifact_dir"]),
        [dataset],
        assets=[asset],
        payout_rate=float(payout),
        simulate=True,
    )
    raw_rows = payload.get("candidate_records")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ValueError(
            "package evaluation returned no candidate_records; "
            "use a v4/v5 dataset compatible with the package"
        )
    rows: list[Dict[str, Any]] = []
    for row in raw_rows:
        if not isinstance(row, Mapping):
            continue
        probability = row.get("probability")
        if isinstance(probability, bool) or not isinstance(
            probability, (int, float)
        ):
            continue
        rows.append(
            {
                "probability": float(probability),
                "win": bool(row.get("win")),
                "timestamp": row.get("timestamp"),
            }
        )
    if not rows:
        raise ValueError("package evaluation rows have no usable probabilities")
    return rows, payload


def _validate_generated_profile(
    payload: Mapping[str, Any],
    *,
    asset: str,
    tier: str,
    payout: float,
) -> None:
    if str(payload.get("asset") or "") != asset:
        raise ValueError("generated tier profile asset mismatch")
    if validate_trained_tier(payload.get("tier")) != tier:
        raise ValueError("generated tier profile tier mismatch")
    condition_risk = validate_condition_risk(payload.get("condition_risk"))
    if not condition_risk:
        raise ValueError("generated tier profile has empty condition_risk")
    admission = validate_trained_admission(payload.get("admission"))
    floor = admission.get("min_probability")
    breakeven = payout_breakeven(payout)
    if floor is not None and float(floor) + ADMISSION_TOLERANCE < breakeven:
        raise ValueError("generated tier admission floor is below break-even")
    validate_trained_cooldown(payload.get("signal_cooldown_seconds"))


def run_tier_profiles(
    args: argparse.Namespace,
    *,
    root: Path = ROOT,
) -> int:
    try:
        package = resolve_trained_package(args.package, root=root)
        asset = str(args.asset or package["asset"]).strip()
        if not asset:
            raise ValueError("asset is required")
        payout = (
            float(args.payout)
            if args.payout is not None
            else float(package.get("payout_rate") or 0.86)
        )
        package_threshold = package.get("package_threshold")
        base_risk_path: Optional[Path] = None
        base_profile: Optional[Mapping[str, Any]] = None
        if args.base_risk:
            base_risk_path = _resolve_path(args.base_risk, root)
        else:
            implied = root / "config" / "risk" / asset / "risk-v1.json"
            if implied.is_file():
                base_risk_path = implied
        if base_risk_path is not None:
            if not base_risk_path.is_file():
                raise ValueError(f"base risk profile is missing: {base_risk_path}")
            base_profile = load_risk_profile(base_risk_path)
            if base_profile.get("asset") not in (None, "", asset):
                raise ValueError(
                    f"base risk profile asset {base_profile.get('asset')!r} "
                    f"does not match {asset!r}"
                )
            if args.payout is None and package.get("payout_rate") is None:
                fit = (
                    base_profile.get("fit_metadata")
                    if isinstance(base_profile.get("fit_metadata"), Mapping)
                    else {}
                )
                if fit.get("payout") is not None:
                    payout = float(fit["payout"])
        rows: list[Dict[str, Any]] = []
        evaluation_payload: Dict[str, Any] = {}
        if args.dataset:
            dataset = _resolve_path(args.dataset, root)
            if not dataset.is_file():
                raise ValueError(f"dataset is missing: {dataset}")
            rows, evaluation_payload = _evaluation_rows(
                package,
                dataset,
                asset=asset,
                payout=payout,
            )
        manifest_display = (
            _relative_display(package["manifest_path"], root)
            if package.get("manifest_path") is not None
            else None
        )
        bundle = build_all_trained_tier_profiles(
            asset=asset,
            payout=payout,
            package_threshold=(
                float(package_threshold)
                if package_threshold is not None
                else None
            ),
            base_profile=base_profile,
            package_manifest=manifest_display,
            package_version=package.get("version"),
            evaluation_rows=rows or None,
        )
        for tier, payload in bundle["profiles"].items():
            payload["fit_metadata"]["package_artifact"] = _relative_display(
                Path(package["artifact_dir"]), root
            )
            if args.dataset:
                payload["fit_metadata"]["dataset"] = _relative_display(
                    _resolve_path(args.dataset, root), root
                )
            _validate_generated_profile(
                payload, asset=asset, tier=tier, payout=payout
            )
    except Exception as exc:
        print(f"tier-profiles: {exc}")
        return 2

    written: Dict[str, str] = {}
    if args.write:
        output_dir = _resolve_path(args.output_dir, root)
        for tier in ("conservative", "balanced", "aggressive"):
            payload = bundle["profiles"][tier]
            destination = output_dir / asset / f"{tier}.json"
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(profile_json(payload), encoding="utf-8")
            # Reload through the same validator runtime startup uses.
            loaded = load_risk_profile(destination)
            if loaded.get("tier") != tier:
                print(f"tier-profiles: written profile failed reload: {destination}")
                return 2
            written[tier] = str(destination)

    report = {
        "asset": asset,
        "payout": payout,
        "breakeven": bundle["breakeven"],
        "package_manifest": manifest_display,
        "package_version": bundle.get("package_version"),
        "package_threshold": bundle.get("package_filter_threshold"),
        "base_risk_profile": (
            _relative_display(base_risk_path, root)
            if base_risk_path is not None
            else None
        ),
        "dataset": (
            _relative_display(_resolve_path(args.dataset, root), root)
            if args.dataset
            else None
        ),
        "written": written,
        "tiers": bundle["report"],
    }
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    print(
        f"asset={asset} payout={payout:g} breakeven={bundle['breakeven']} "
        f"package_threshold={bundle.get('package_filter_threshold')}"
    )
    for tier in ("conservative", "balanced", "aggressive"):
        row = report["tiers"][tier]
        evaluation = row.get("evaluation") or {}
        passed = evaluation.get("passed")
        candidates = evaluation.get("candidates")
        win_rate = evaluation.get("win_rate")
        ev = evaluation.get("expected_value")
        line = (
            f"  {tier:<12} floor={row['admission_min_probability']:.6f} "
            f"cooldown={row['signal_cooldown_seconds']:g}s "
            f"actions={row['condition_actions']}"
        )
        if candidates is not None:
            line += (
                f" passed={passed}/{candidates} "
                f"win_rate={win_rate} ev={ev}"
            )
        if tier in written:
            line += f" -> {written[tier]}"
        print(line)
    if not args.write:
        print("dry-run: pass --write to write profile files")
    return 0


def add_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "tier-profiles",
        help=(
            "Build conservative/balanced/aggressive trained risk profiles "
            "(admission, condition risk, cooldown)"
        ),
    )
    parser.add_argument(
        "--package",
        required=True,
        help="trained package manifest JSON, artifact directory, or metadata.json",
    )
    parser.add_argument(
        "--dataset",
        default=None,
        help="optional v4/v5 dataset for coverage/EV evaluation and provenance",
    )
    parser.add_argument(
        "--asset",
        default=None,
        help="override asset (default: package asset)",
    )
    parser.add_argument(
        "--payout",
        type=float,
        default=None,
        help="override payout rate (default: package payout or 0.86)",
    )
    parser.add_argument(
        "--base-risk",
        default=None,
        help=(
            "base risk profile for condition-risk derivation "
            "(default: config/risk/<asset>/risk-v1.json if present)"
        ),
    )
    parser.add_argument(
        "--output-dir",
        default="config/risk",
        help="root directory for <asset>/<tier>.json (default: config/risk)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="write the three tier profile files (default: dry-run)",
    )
    parser.add_argument("--json", action="store_true")
    return parser


__all__ = [
    "add_parser",
    "resolve_trained_package",
    "run_tier_profiles",
]
