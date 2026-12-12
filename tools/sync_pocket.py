"""Sync the IQ-owned ``pocket_core`` snapshot from a Pocket Auto v3 checkout.

The IQ Option bot is an independent project. This tool copies the explicitly
allowed Pocket source files into ``pocket_core/``, rewrites imports to the
``pocket_core`` namespace, verifies the pinned source hashes, and records a
deterministic target manifest.

The allowlist lives in ``tools/pocket_sync.json``. Use ``--refresh`` after a
reviewed Pocket change to update the pinned hashes, then run the sync.

Examples::

    python -m tools.sync_pocket --source ..\\pocket-auto-v3 --refresh
    python -m tools.sync_pocket --source ..\\pocket-auto-v3 --check
    python -m tools.sync_pocket --source ..\\pocket-auto-v3
    python -m tools.sync_pocket --source ..\\pocket-auto-v3 --force
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_CONFIG = Path("tools") / "pocket_sync.json"
TARGET_MANIFEST_RELATIVE = Path("pocket_core") / "SYNC_MANIFEST.json"
SYNC_SCHEMA_VERSION = 1
NAMESPACE = "pocket_core"
INTERNAL_PREFIXES = ("core", "engines", "utils", "runner", "tools", "scripts")
MODULE_ALIASES = {
    "core": "core/contracts.py",
}
EXPECTED_ARTIFACT_SCHEMA = 3
EXPECTED_FEATURE_SCHEMA = "5.0.0"
EXPECTED_FILTER_FEATURE_SCHEMA = "1.0.0"
EXPECTED_EVENT_EXPIRY_SECONDS = 60
DATA_PREFIX = "data/"
MODEL_FILE_NAMES = ("metadata.json", "directional_60s.joblib", "filter.joblib")


class SyncError(RuntimeError):
    """Raised when the source, config, or target is unsafe or inconsistent."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"Cannot read JSON {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise SyncError(f"Expected a JSON object: {path}")
    return payload


def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    path.write_bytes(rendered.encode("utf-8"))


def _normalize_rel(value: str) -> str:
    return str(value).replace("\\", "/").strip()


def _safe_source_rel(source_rel: str, source_root: Path) -> str:
    normalized = _normalize_rel(source_rel)
    if not normalized:
        raise SyncError("Source path must not be empty")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise SyncError(f"Source path must be relative: {source_rel!r}")
    parts = PurePosixPath(normalized).parts
    if ".." in parts:
        raise SyncError(f"Source path must not contain '..': {source_rel!r}")
    resolved = (source_root / normalized).resolve()
    root = source_root.resolve()
    if not resolved.is_relative_to(root):
        raise SyncError(f"Source path escapes the Pocket checkout: {source_rel!r}")
    if not resolved.is_file():
        raise SyncError(f"Source file is missing: {resolved}")
    return normalized


def _safe_target_rel(
    target_rel: str,
    *,
    prefixes: Sequence[str] = (f"{NAMESPACE}/",),
) -> str:
    normalized = _normalize_rel(target_rel)
    if not normalized:
        raise SyncError("Target path must not be empty")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise SyncError(f"Target path must be relative: {target_rel!r}")
    parts = PurePosixPath(normalized).parts
    if ".." in parts:
        raise SyncError(f"Target path must not contain '..': {target_rel!r}")
    if not any(normalized.startswith(prefix) for prefix in prefixes):
        raise SyncError(
            f"Target path must start with one of {tuple(prefixes)}: {target_rel!r}"
        )
    return normalized


def _safe_source_dir(source_rel: str, source_root: Path) -> str:
    normalized = _normalize_rel(source_rel)
    if not normalized:
        raise SyncError("Source directory must not be empty")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise SyncError(f"Source directory must be relative: {source_rel!r}")
    parts = PurePosixPath(normalized).parts
    if ".." in parts:
        raise SyncError(f"Source directory must not contain '..': {source_rel!r}")
    resolved = (source_root / normalized).resolve()
    root = source_root.resolve()
    if not resolved.is_relative_to(root):
        raise SyncError(f"Source directory escapes the Pocket checkout: {source_rel!r}")
    if not resolved.is_dir():
        raise SyncError(f"Source directory is missing: {resolved}")
    return normalized


def _safe_model_file_name(name: str) -> str:
    normalized = _normalize_rel(name)
    if not normalized:
        raise SyncError("Model file name must not be empty")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise SyncError(f"Model file name must be relative: {name!r}")
    parts = PurePosixPath(normalized).parts
    if ".." in parts or len(parts) != 1:
        raise SyncError(
            f"Model file name must be a single relative file: {name!r}"
        )
    if normalized == "sessions" or normalized.startswith("sessions/"):
        raise SyncError("Pocket sessions/ must not be copied")
    if normalized not in MODEL_FILE_NAMES:
        raise SyncError(
            f"Unsupported model file {name!r}; expected one of {MODEL_FILE_NAMES}"
        )
    return normalized


def _source_commit(source_root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(source_root), "rev-parse", "HEAD"],
            capture_output=True,
            check=False,
            text=True,
        )
    except OSError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _source_dirty(source_root: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "-C", str(source_root), "status", "--porcelain"],
            capture_output=True,
            check=False,
            text=True,
        )
    except OSError:
        return False
    if result.returncode != 0:
        return False
    return bool(result.stdout.strip())


def _is_internal(module: str) -> bool:
    return any(
        module == prefix or module.startswith(f"{prefix}.")
        for prefix in INTERNAL_PREFIXES
    )


def _is_forbidden(module: str, forbidden: Sequence[str]) -> bool:
    return any(
        module == prefix or module.startswith(f"{prefix}.")
        for prefix in forbidden
    )


def _resolve_module(module: str, source_root: Path) -> Optional[str]:
    if module in MODULE_ALIASES:
        return MODULE_ALIASES[module]
    relative = module.replace(".", "/")
    for candidate in (f"{relative}.py", f"{relative}/__init__.py"):
        if (source_root / candidate).is_file():
            return candidate
    return None


def _relative_candidates(
    path: Path,
    node: ast.ImportFrom,
    source_root: Path,
) -> Iterable[str]:
    base = path.parent
    for _ in range(max(0, node.level - 1)):
        base = base.parent
    names = [node.module] if node.module else [alias.name for alias in node.names]
    for name in names:
        relative = str(name).replace(".", "/")
        for candidate in (base / f"{relative}.py", base / relative / "__init__.py"):
            if candidate.is_file():
                try:
                    yield _normalize_rel(str(candidate.relative_to(source_root)))
                except ValueError:
                    continue


def _import_targets(path: Path, source_root: Path) -> Iterable[Tuple[str, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                for source in _relative_candidates(path, node, source_root):
                    yield "relative", source
            elif node.module:
                yield "absolute", node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                yield "absolute", alias.name


def _validate_source_imports(
    source_rel: str,
    source_root: Path,
    files_by_source: Dict[str, Dict[str, Any]],
    forbidden: Sequence[str],
) -> None:
    path = source_root / source_rel
    for kind, target in _import_targets(path, source_root):
        if kind == "relative":
            if target not in files_by_source:
                raise SyncError(
                    f"Relative dependency {target!r} in {source_rel} is not in "
                    "tools/pocket_sync.json"
                )
            continue
        module = target
        if not _is_internal(module):
            continue
        if _is_forbidden(module, forbidden):
            raise SyncError(f"Forbidden import {module!r} in {source_rel}")
        resolved = _resolve_module(module, source_root)
        if resolved is None:
            raise SyncError(f"Cannot resolve internal import {module!r} in {source_rel}")
        if resolved not in files_by_source:
            raise SyncError(
                f"Dependency {resolved!r} of {source_rel} is not in "
                "tools/pocket_sync.json"
            )


def _rewrite_imports(text: str, import_map: Dict[str, str]) -> str:
    for key in sorted(import_map, key=len, reverse=True):
        value = import_map[key]
        key_pattern = re.escape(key)
        text = re.sub(
            rf"(from\s+{key_pattern})(\.|\s+import)",
            rf"from {value}\2",
            text,
        )
        text = re.sub(
            rf"(import\s+{key_pattern})(\.|\s|$)",
            rf"import {value}\2",
            text,
        )
    return text


def _validate_rewritten(target_rel: str, content: str) -> None:
    if not target_rel.endswith(".py"):
        return
    tree = ast.parse(content, filename=target_rel)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            module = node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _is_internal(alias.name):
                    raise SyncError(
                        f"Unrewritten Pocket import {alias.name!r} in {target_rel}"
                    )
            continue
        else:
            continue
        if _is_internal(module):
            raise SyncError(
                f"Unrewritten Pocket import {module!r} in {target_rel}"
            )


def _load_models(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_models = config.get("models")
    if raw_models is None:
        return []
    if not isinstance(raw_models, list):
        raise SyncError("Config models must be a list")
    models: List[Dict[str, Any]] = []
    seen_keys = set()
    seen_targets = set()
    seen_manifests = set()
    for raw in raw_models:
        if not isinstance(raw, dict):
            raise SyncError("Config model entries must be objects")
        asset = str(raw.get("asset", "")).strip()
        version = str(raw.get("version", "")).strip()
        if not asset or not version:
            raise SyncError("Each model entry needs asset and version")
        promotion_scope = str(raw.get("promotion_scope", "paper")).strip()
        if promotion_scope != "paper":
            raise SyncError(
                "Only paper model scopes are supported in this slice; "
                f"got {promotion_scope!r}"
            )
        source_optional = bool(raw.get("source_optional", False))
        source = _normalize_rel(str(raw.get("source", "")))
        target = _safe_target_rel(
            str(raw.get("target", "")),
            prefixes=(DATA_PREFIX,),
        )
        manifest = _safe_target_rel(
            str(raw.get("manifest", "")),
            prefixes=(DATA_PREFIX,),
        )
        if not source:
            raise SyncError(f"Model {asset}/{version} has no source directory")
        raw_files = raw.get("files")
        if not isinstance(raw_files, list) or not raw_files:
            raise SyncError(f"Model {asset}/{version} has no files list")
        files: List[Dict[str, str]] = []
        names = set()
        for file_entry in raw_files:
            if not isinstance(file_entry, dict):
                raise SyncError("Model file entries must be objects")
            name = _safe_model_file_name(str(file_entry.get("name", "")))
            if name in names:
                raise SyncError(f"Duplicate model file {name!r} in {asset}/{version}")
            names.add(name)
            files.append(
                {
                    "name": name,
                    "sha256": str(file_entry.get("sha256", "")).strip(),
                }
            )
        missing = set(MODEL_FILE_NAMES) - names
        if missing:
            raise SyncError(
                f"Model {asset}/{version} is missing required files: {sorted(missing)}"
            )
        key = f"{asset}/{version}"
        if key in seen_keys:
            raise SyncError(f"Duplicate model entry: {key}")
        if target in seen_targets:
            raise SyncError(f"Duplicate model target: {target}")
        if manifest in seen_manifests:
            raise SyncError(f"Duplicate model manifest target: {manifest}")
        seen_keys.add(key)
        seen_targets.add(target)
        seen_manifests.add(manifest)
        models.append(
            {
                "asset": asset,
                "version": version,
                "source": source,
                "target": target,
                "manifest": manifest,
                "promotion_scope": promotion_scope,
                "source_optional": source_optional,
                "files": sorted(files, key=lambda item: item["name"]),
            }
        )
    return sorted(models, key=lambda item: (item["asset"], item["version"]))


def _validate_model_metadata(
    source_dir: Path,
    entry: Dict[str, Any],
) -> Dict[str, Any]:
    metadata = _load_json(source_dir / "metadata.json")
    version = str(metadata.get("version", ""))
    if version != entry["version"]:
        raise SyncError(
            f"Model metadata version {version!r} does not match "
            f"{entry['version']!r} for {entry['asset']}"
        )
    if metadata.get("artifact_schema_version") != EXPECTED_ARTIFACT_SCHEMA:
        raise SyncError(
            f"Model {entry['asset']}/{entry['version']} has unsupported "
            "artifact_schema_version"
        )
    if metadata.get("feature_schema_version") != EXPECTED_FEATURE_SCHEMA:
        raise SyncError(
            f"Model {entry['asset']}/{entry['version']} has incompatible "
            "feature_schema_version"
        )
    if (
        metadata.get("filter_feature_schema_version")
        != EXPECTED_FILTER_FEATURE_SCHEMA
    ):
        raise SyncError(
            f"Model {entry['asset']}/{entry['version']} has incompatible "
            "filter_feature_schema_version"
        )
    if metadata.get("fixed_expiry_seconds") != EXPECTED_EVENT_EXPIRY_SECONDS:
        raise SyncError(
            f"Model {entry['asset']}/{entry['version']} does not use the "
            "fixed 60-second event expiry"
        )
    assets = metadata.get("assets") or ([metadata.get("asset")] if metadata.get("asset") else [])
    if (
        entry["asset"] not in assets
        and metadata.get("unknown_asset_policy") != "all_zero_one_hot"
    ):
        raise SyncError(
            f"Model {entry['asset']}/{entry['version']} was not trained for "
            f"{entry['asset']!r} and does not allow unknown assets"
        )
    directional = metadata.get("directional")
    filter_block = metadata.get("filter")
    if not isinstance(directional, dict) or not isinstance(filter_block, dict):
        raise SyncError(
            f"Model {entry['asset']}/{entry['version']} lacks directional/filter metadata"
        )
    if not isinstance(directional.get("dead_band"), (int, float)):
        raise SyncError("Model directional dead_band is missing")
    if not isinstance(filter_block.get("threshold"), (int, float)):
        raise SyncError("Model filter threshold is missing")
    for label, block in (("directional", directional), ("filter", filter_block)):
        preprocessor = block.get("preprocessor")
        if not isinstance(preprocessor, dict) or not isinstance(
            preprocessor.get("medians"), dict
        ):
            raise SyncError(f"Model {label} preprocessor medians are missing")
    if not isinstance(metadata.get("feature_names"), list) or not metadata[
        "feature_names"
    ]:
        raise SyncError("Model directional feature_names are missing")
    if not isinstance(metadata.get("filter_feature_names"), list) or not metadata[
        "filter_feature_names"
    ]:
        raise SyncError("Model filter feature_names are missing")
    return metadata


def _model_manifest(
    entry: Dict[str, Any],
    source_commit: str,
) -> Dict[str, Any]:
    return {
        "asset": entry["asset"],
        "version": entry["version"],
        "artifact_schema_version": EXPECTED_ARTIFACT_SCHEMA,
        "feature_schema_version": EXPECTED_FEATURE_SCHEMA,
        "artifact_path": entry["target"],
        "promotion_scope": "paper",
        "promotion_eligible": False,
        "promotion_review_ok": False,
        "approval_status": "imported",
        "promotion_reasons": [
            f"Imported from Pocket package {entry['source']}; "
            "paper-only until IQ review"
        ],
        "source_commit": source_commit,
        "source_package": entry["source"],
    }


def _refresh_models(
    config: Dict[str, Any],
    source_root: Path,
) -> List[Dict[str, Any]]:
    models = _load_models(config)
    for entry in models:
        source_path = source_root / entry["source"]
        if not source_path.is_dir():
            if entry.get("source_optional"):
                print(
                    f"Skipping missing optional model source {entry['source']}; "
                    "keeping the pinned hashes"
                )
                continue
            raise SyncError(f"Model source directory is missing: {source_path}")
        source_dir = _safe_source_dir(entry["source"], source_root)
        entry["source"] = source_dir
        for file_entry in entry["files"]:
            source_file = source_root / source_dir / file_entry["name"]
            if not source_file.is_file():
                raise SyncError(f"Model file is missing: {source_file}")
            file_entry["sha256"] = _sha256(source_file)
        _validate_model_metadata(source_root / source_dir, entry)
    return models


def _refresh_config(
    source_root: Path,
    config_path: Path,
    *,
    refresh_core: bool = True,
    refresh_models: bool = False,
) -> int:
    config = _load_config(config_path)
    if refresh_core:
        files = config.get("files")
        if not isinstance(files, list):
            raise SyncError("Config files must be a list")
        for entry in files:
            if not isinstance(entry, dict):
                raise SyncError("Config file entries must be objects")
            source_rel = _safe_source_rel(str(entry.get("source", "")), source_root)
            entry["source"] = source_rel
            entry["sha256"] = _sha256(source_root / source_rel)
        config["files"] = sorted(files, key=lambda item: str(item.get("source", "")))
    if refresh_models:
        config["models"] = _refresh_models(config, source_root)
    _write_json(config_path, config)
    print(f"Refreshed hashes in {config_path}")
    return 0


def _load_config(config_path: Path) -> Dict[str, Any]:
    config = _load_json(config_path)
    if config.get("sync_schema_version") != SYNC_SCHEMA_VERSION:
        raise SyncError(
            "Unsupported tools/pocket_sync.json sync_schema_version; "
            f"expected {SYNC_SCHEMA_VERSION}"
        )
    if config.get("namespace") != NAMESPACE:
        raise SyncError(
            f"Config namespace must be {NAMESPACE!r}, "
            f"got {config.get('namespace')!r}"
        )
    import_map = config.get("import_map")
    if not isinstance(import_map, dict) or not import_map:
        raise SyncError("Config import_map must be a non-empty object")
    config["import_map"] = {str(key): str(value) for key, value in import_map.items()}
    forbidden = config.get("forbidden_imports")
    if not isinstance(forbidden, list):
        raise SyncError("Config forbidden_imports must be a list")
    config["forbidden_imports"] = [str(item) for item in forbidden]
    files = config.get("files")
    if not isinstance(files, list) or not files:
        raise SyncError("Config files must be a non-empty list")
    generated = config.get("generated_inits")
    if generated is None:
        generated = []
    if not isinstance(generated, list):
        raise SyncError("Config generated_inits must be a list")
    config["generated_inits"] = [str(item) for item in generated]
    config["models"] = _load_models(config)
    return config


def _prepare_files(
    config: Dict[str, Any],
    source_root: Path,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]], List[str]]:
    files_by_source: Dict[str, Dict[str, Any]] = {}
    files_by_target: Dict[str, Dict[str, Any]] = {}
    generated_targets: List[str] = []

    for entry in config["files"]:
        if not isinstance(entry, dict):
            raise SyncError("Config file entries must be objects")
        source_rel = _safe_source_rel(str(entry.get("source", "")), source_root)
        target_rel = _safe_target_rel(str(entry.get("target", "")))
        expected_hash = str(entry.get("sha256", "")).strip()
        if not expected_hash:
            raise SyncError(
                f"Missing pinned sha256 for {source_rel}; run --refresh"
            )
        actual_hash = _sha256(source_root / source_rel)
        if actual_hash != expected_hash:
            raise SyncError(
                f"Source hash mismatch for {source_rel}; "
                "review the Pocket change and run --refresh"
            )
        if source_rel in files_by_source:
            raise SyncError(f"Duplicate source entry: {source_rel}")
        if target_rel in files_by_target:
            raise SyncError(f"Duplicate target entry: {target_rel}")
        normalized = {
            "source": source_rel,
            "target": target_rel,
            "sha256": expected_hash,
        }
        files_by_source[source_rel] = normalized
        files_by_target[target_rel] = normalized

    for target in config["generated_inits"]:
        target_rel = _safe_target_rel(target)
        if target_rel in files_by_target:
            raise SyncError(f"Generated init collides with a copied target: {target_rel}")
        files_by_target[target_rel] = {
            "source": None,
            "target": target_rel,
            "sha256": None,
        }
        generated_targets.append(target_rel)

    return files_by_source, files_by_target, generated_targets


def _previous_manifest(target_root: Path) -> Dict[str, Any]:
    path = target_root / TARGET_MANIFEST_RELATIVE
    if not path.is_file():
        return {}
    previous = _load_json(path)
    files = previous.get("files")
    if files is not None and not isinstance(files, dict):
        raise SyncError(f"Corrupt target manifest files map: {path}")
    return previous


def _target_manifest(
    config: Dict[str, Any],
    source_root: Path,
    files: Dict[str, Dict[str, Any]],
    models: Dict[str, Dict[str, Any]],
    conflicts: Sequence[str],
) -> Dict[str, Any]:
    return {
        "sync_schema_version": SYNC_SCHEMA_VERSION,
        "concepts_version": config.get("concepts_version", ""),
        "namespace": NAMESPACE,
        "source_commit": _source_commit(source_root),
        "source_dirty": _source_dirty(source_root),
        "runtime_dependencies": list(config.get("runtime_dependencies", [])),
        "conflicts": sorted(conflicts),
        "files": files,
        "models": models,
    }


def _sync_core(
    config: Dict[str, Any],
    source_root: Path,
    target_root: Path,
    previous_files: Dict[str, Any],
    *,
    check: bool,
    force: bool,
) -> Tuple[Dict[str, Dict[str, Any]], List[str], int]:
    files_by_source, files_by_target, _ = _prepare_files(config, source_root)
    for source_rel in files_by_source:
        _validate_source_imports(
            source_rel,
            source_root,
            files_by_source,
            config["forbidden_imports"],
        )

    written: Dict[str, Dict[str, Any]] = {}
    conflicts: List[str] = []
    changed = 0

    for target_rel in sorted(files_by_target):
        entry = files_by_target[target_rel]
        source_rel = entry["source"]
        if source_rel is None:
            content = ""
            source_hash = None
        else:
            content = _rewrite_imports(
                (source_root / source_rel).read_text(encoding="utf-8"),
                config["import_map"],
            )
            _validate_rewritten(target_rel, content)
            source_hash = entry["sha256"]

        desired_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        target_path = target_root / target_rel
        current_hash = _sha256(target_path) if target_path.is_file() else None
        previous_entry = previous_files.get(target_rel)
        previous_hash = (
            previous_entry.get("target_sha256")
            if isinstance(previous_entry, dict)
            else None
        )
        previous_conflict = bool(
            previous_entry.get("conflict")
            if isinstance(previous_entry, dict)
            else False
        )
        local_edit = (
            current_hash is not None
            and current_hash != desired_hash
            and (
                previous_conflict
                or previous_hash is None
                or current_hash != previous_hash
            )
        )

        if local_edit and not force:
            conflicts.append(target_rel)
            print(f"CONFLICT {target_rel}", file=sys.stderr)
            if not check:
                incoming = target_path.with_name(target_path.name + ".incoming")
                incoming.parent.mkdir(parents=True, exist_ok=True)
                incoming.write_bytes(content.encode("utf-8"))
                print(f"  wrote {incoming.name}", file=sys.stderr)
            written[target_rel] = {
                "source": source_rel,
                "source_sha256": source_hash,
                "target_sha256": current_hash,
                "conflict": True,
            }
            continue

        if current_hash != desired_hash:
            changed += 1
            if not check:
                target_path.parent.mkdir(parents=True, exist_ok=True)
                target_path.write_bytes(content.encode("utf-8"))
                stale_incoming = target_path.with_name(target_path.name + ".incoming")
                if stale_incoming.is_file():
                    stale_incoming.unlink()

        written[target_rel] = {
            "source": source_rel,
            "source_sha256": source_hash,
            "target_sha256": desired_hash,
        }
    return written, conflicts, changed


def _sync_models(
    config: Dict[str, Any],
    source_root: Path,
    target_root: Path,
    previous_models: Dict[str, Any],
    *,
    check: bool,
    force: bool,
) -> Tuple[Dict[str, Dict[str, Any]], List[str], int]:
    written: Dict[str, Dict[str, Any]] = {}
    conflicts: List[str] = []
    changed = 0
    source_commit = _source_commit(source_root)

    for entry in config["models"]:
        source_path = source_root / entry["source"]
        source_available = source_path.is_dir()
        if not source_available and not entry.get("source_optional"):
            raise SyncError(f"Model source directory is missing: {source_path}")
        target_dir = _safe_target_rel(
            entry["target"],
            prefixes=(DATA_PREFIX,),
        )
        manifest_rel = _safe_target_rel(
            entry["manifest"],
            prefixes=(DATA_PREFIX,),
        )
        key = f"{entry['asset']}/{entry['version']}"
        source_dir = str(entry["source"])

        file_hashes: Dict[str, str] = {}
        if source_available:
            source_dir = _safe_source_dir(entry["source"], source_root)
            for file_entry in entry["files"]:
                name = _safe_model_file_name(file_entry["name"])
                source_file = source_root / source_dir / name
                if not source_file.is_file():
                    raise SyncError(f"Model file is missing: {source_file}")
                actual_hash = _sha256(source_file)
                expected_hash = str(file_entry.get("sha256", "")).strip()
                if not expected_hash:
                    raise SyncError(
                        f"Missing pinned sha256 for model file {key}/{name}; "
                        "run --refresh"
                    )
                if actual_hash != expected_hash:
                    raise SyncError(
                        f"Model hash mismatch for {key}/{name}; review the Pocket "
                        "change and run --refresh"
                    )
                file_hashes[name] = expected_hash
            _validate_model_metadata(source_root / source_dir, entry)
        else:
            print(
                f"Using pinned vendored model {key}; source {entry['source']} "
                "is absent",
                file=sys.stderr,
            )
            for file_entry in entry["files"]:
                name = _safe_model_file_name(file_entry["name"])
                expected_hash = str(file_entry.get("sha256", "")).strip()
                if not expected_hash:
                    raise SyncError(
                        f"Missing pinned sha256 for model file {key}/{name}; "
                        "restore the source package and run --refresh"
                    )
                target_file = target_root / target_dir / name
                if not target_file.is_file():
                    raise SyncError(
                        f"Model source is absent and the vendored target is "
                        f"incomplete: {target_file}"
                    )
                if _sha256(target_file) != expected_hash:
                    raise SyncError(
                        f"Model source is absent and the vendored target drifted: "
                        f"{target_file}; restore the source package"
                    )
                file_hashes[name] = expected_hash

        previous_model = previous_models.get(key, {})
        manifest_source_commit = source_commit
        if not source_available and isinstance(previous_model, dict):
            previous_manifest_path = target_root / manifest_rel
            if previous_manifest_path.is_file():
                try:
                    previous_manifest = json.loads(
                        previous_manifest_path.read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError):
                    previous_manifest = {}
                if isinstance(previous_manifest, dict):
                    manifest_source_commit = (
                        str(previous_manifest.get("source_commit") or "")
                        or source_commit
                    )
        previous_files = (
            previous_model.get("files", {})
            if isinstance(previous_model, dict)
            else {}
        )
        written_files: Dict[str, Dict[str, Any]] = {}
        for name, source_hash in file_hashes.items():
            target_rel = f"{target_dir}/{name}"
            target_path = target_root / target_rel
            current_hash = _sha256(target_path) if target_path.is_file() else None
            previous_entry = previous_files.get(name)
            previous_hash = (
                previous_entry.get("target_sha256")
                if isinstance(previous_entry, dict)
                else None
            )
            previous_conflict = bool(
                previous_entry.get("conflict")
                if isinstance(previous_entry, dict)
                else False
            )
            local_edit = (
                current_hash is not None
                and current_hash != source_hash
                and (
                    previous_conflict
                    or previous_hash is None
                    or current_hash != previous_hash
                )
            )
            if local_edit and not force:
                conflicts.append(target_rel)
                print(f"CONFLICT {target_rel}", file=sys.stderr)
                if not check:
                    incoming = target_path.with_name(target_path.name + ".incoming")
                    incoming.parent.mkdir(parents=True, exist_ok=True)
                    incoming.write_bytes(
                        (source_root / source_dir / name).read_bytes()
                    )
                    print(f"  wrote {incoming.name}", file=sys.stderr)
                written_files[name] = {
                    "source_sha256": source_hash,
                    "target_sha256": current_hash,
                    "conflict": True,
                }
                continue
            if current_hash != source_hash:
                changed += 1
                if not check:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    target_path.write_bytes(
                        (source_root / source_dir / name).read_bytes()
                    )
                    stale_incoming = target_path.with_name(
                        target_path.name + ".incoming"
                    )
                    if stale_incoming.is_file():
                        stale_incoming.unlink()
            written_files[name] = {
                "source_sha256": source_hash,
                "target_sha256": source_hash,
            }

        manifest_payload = _model_manifest(entry, manifest_source_commit)
        manifest_bytes = (
            json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_path = target_root / manifest_rel
        current_manifest_hash = (
            _sha256(manifest_path) if manifest_path.is_file() else None
        )
        previous_manifest_hash = (
            previous_model.get("manifest_sha256")
            if isinstance(previous_model, dict)
            else None
        )
        previous_manifest_conflict = bool(
            previous_model.get("manifest_conflict")
            if isinstance(previous_model, dict)
            else False
        )
        manifest_local_edit = (
            current_manifest_hash is not None
            and current_manifest_hash != manifest_hash
            and (
                previous_manifest_conflict
                or previous_manifest_hash is None
                or current_manifest_hash != previous_manifest_hash
            )
        )
        if manifest_local_edit and not force:
            conflicts.append(manifest_rel)
            print(f"CONFLICT {manifest_rel}", file=sys.stderr)
            if not check:
                incoming = manifest_path.with_name(manifest_path.name + ".incoming")
                incoming.parent.mkdir(parents=True, exist_ok=True)
                incoming.write_bytes(manifest_bytes)
                print(f"  wrote {incoming.name}", file=sys.stderr)
            manifest_written_hash = current_manifest_hash
            manifest_conflict = True
        else:
            if current_manifest_hash != manifest_hash:
                changed += 1
                if not check:
                    manifest_path.parent.mkdir(parents=True, exist_ok=True)
                    manifest_path.write_bytes(manifest_bytes)
                    stale_incoming = manifest_path.with_name(
                        manifest_path.name + ".incoming"
                    )
                    if stale_incoming.is_file():
                        stale_incoming.unlink()
            manifest_written_hash = manifest_hash
            manifest_conflict = False

        written[key] = {
            "asset": entry["asset"],
            "version": entry["version"],
            "source": source_dir,
            "target": target_dir,
            "manifest": manifest_rel,
            "manifest_sha256": manifest_written_hash,
            "manifest_conflict": manifest_conflict,
            "files": written_files,
        }
    return written, conflicts, changed


def sync(
    source_root: Path,
    target_root: Path,
    *,
    config_path: Optional[Path] = None,
    check: bool = False,
    force: bool = False,
    sync_core: bool = True,
    sync_models: bool = False,
) -> int:
    source_root = source_root.resolve()
    target_root = target_root.resolve()
    config_file = Path(config_path) if config_path else DEFAULT_CONFIG
    if not config_file.is_absolute():
        config_file = target_root / config_file
    config = _load_config(config_file)

    previous = _previous_manifest(target_root)
    previous_files = previous.get("files", {})
    if not isinstance(previous_files, dict):
        previous_files = {}
    previous_models = previous.get("models", {})
    if not isinstance(previous_models, dict):
        previous_models = {}
    previous_conflicts = previous.get("conflicts", [])
    if not isinstance(previous_conflicts, list):
        previous_conflicts = []

    written: Dict[str, Dict[str, Any]] = previous_files
    models_written: Dict[str, Dict[str, Any]] = previous_models
    conflicts: List[str] = []
    changed = 0

    if sync_core:
        written, core_conflicts, core_changed = _sync_core(
            config,
            source_root,
            target_root,
            previous_files,
            check=check,
            force=force,
        )
        conflicts.extend(core_conflicts)
        changed += core_changed
    if sync_models:
        models_written, model_conflicts, model_changed = _sync_models(
            config,
            source_root,
            target_root,
            previous_models,
            check=check,
            force=force,
        )
        conflicts.extend(model_conflicts)
        changed += model_changed

    if sync_core and sync_models:
        combined_conflicts = conflicts
    else:
        base_conflicts = set(previous_conflicts)
        if sync_core:
            base_conflicts -= set(written)
        if sync_models:
            for model in previous_models.values():
                if not isinstance(model, dict):
                    continue
                target = model.get("target")
                if isinstance(target, str):
                    for name in model.get("files", {}):
                        base_conflicts.discard(f"{target}/{name}")
                manifest = model.get("manifest")
                if isinstance(manifest, str):
                    base_conflicts.discard(manifest)
        combined_conflicts = sorted(base_conflicts | set(conflicts))

    desired_manifest = _target_manifest(
        config,
        source_root,
        written,
        models_written,
        combined_conflicts,
    )
    manifest_path = target_root / TARGET_MANIFEST_RELATIVE
    current_manifest = _load_json(manifest_path) if manifest_path.is_file() else None
    manifest_stale = current_manifest != desired_manifest

    if check:
        if changed:
            print(f"{changed} target file(s) would change", file=sys.stderr)
        if conflicts:
            print(f"{len(conflicts)} conflict(s) would be reported", file=sys.stderr)
        if manifest_stale:
            print("SYNC_MANIFEST.json would change", file=sys.stderr)
        if changed or conflicts or manifest_stale:
            return 1
        print("pocket_core and model packages are current")
        return 0

    _write_json(manifest_path, desired_manifest)
    core_count = len(written) if sync_core else 0
    model_count = len(models_written) if sync_models else 0
    print(
        f"Synced {core_count} core entries and {model_count} model packages; "
        f"{changed} changed."
    )
    if combined_conflicts:
        print(
            f"{len(combined_conflicts)} conflict(s); review .incoming files or rerun with --force.",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        default=os.environ.get("POCKET_AUTO_SOURCE"),
        help="Path to the Pocket Auto v3 checkout (or set POCKET_AUTO_SOURCE).",
    )
    parser.add_argument(
        "--target",
        default=".",
        help="Path to the IQ Option checkout (default: current directory).",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG),
        help="Source allowlist config (default: tools/pocket_sync.json).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Report what would change without writing files.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite locally edited pocket_core files.",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Recompute the pinned source and model hashes in the config.",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--core",
        action="store_true",
        help="Sync pocket_core source files only.",
    )
    scope.add_argument(
        "--models",
        action="store_true",
        help="Sync signal model packages only.",
    )
    scope.add_argument(
        "--all",
        action="store_true",
        help="Sync pocket_core and model packages (default).",
    )
    args = parser.parse_args(argv)

    if not args.source:
        parser.error("--source is required (or set POCKET_AUTO_SOURCE)")
    if args.refresh and (args.check or args.force):
        parser.error("--refresh cannot be combined with --check or --force")

    sync_core = args.core or args.all or not (args.core or args.models or args.all)
    sync_models = args.models or args.all or not (
        args.core or args.models or args.all
    )

    source_root = Path(args.source).resolve()
    target_root = Path(args.target).resolve()
    config_file = Path(args.config)
    if not config_file.is_absolute():
        config_file = target_root / config_file

    try:
        if args.refresh:
            return _refresh_config(
                source_root,
                config_file,
                refresh_core=sync_core,
                refresh_models=sync_models,
            )
        return sync(
            source_root,
            target_root,
            config_path=config_file,
            check=args.check,
            force=args.force,
            sync_core=sync_core,
            sync_models=sync_models,
        )
    except SyncError as exc:
        print(f"sync error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
