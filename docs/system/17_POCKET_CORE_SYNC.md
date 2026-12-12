# Pocket Core Sync

Status: Current

## Overview

The IQ Option bot is an independent project. It vendors the Pocket Auto v3 parts it needs into the top-level `pocket_core/` package instead of importing Pocket Auto at runtime or installing it as a dependency.

The first vendored slice is the event lane:

- shared contracts
- the canonical `DataEngine`, candle history, snapshot builder, shared/derived-free event features, hour auction, physics, and structure
- the `event_driven` model, calibration, chain memory, ledger, and inference helpers
- the signal quality helper
- the Wilson-interval helper used by the event ledger
- the non-blocking event bus
- the broker-time utility

The sync also imports a compatible trained event package from Pocket's `data/signal_models/` and generates a paper-only IQ manifest at `data/models/{asset}/signal_model.json`. The current BTCUSD package is `v8h_pool9_entry30_push`.

Proposal models, `ModelRunner`, the arbiter, broker adapters, execution, reporting, Redis, and Pocket's runner are not part of this slice.

> Compatibility note: the vendored `pocket_core` snapshot and the BTCUSD package share feature schema `5.0.0` and filter schema `1.0.0`. Pocket may contain newer uncommitted location-feature code that is not compatible with this package. Do not refresh `pocket_core` to that code until a package is retrained; the sync pin intentionally stays on the last compatible snapshot.

> Source availability: the Pocket `data/signal_models/BTCUSD_otc/v8h_pool9_entry30_push` source directory is no longer present in the checkout. IQ retains the pinned vendored copy. The model entry is marked `source_optional: true`: the sync verifies the vendored target files against the pinned hashes when the source is absent, and `--refresh --models` skips the missing source. Restore the source package or train a new package before changing the pin.

## Two-Repo Boundary

```text
pocket-auto-v3 (upstream, development input)
  core/...
  engines/data/...
  engines/signal/event_driven/...
  engines/events/...
  engines/risk/bust.py
  utils/time_provider.py
  data/signal_models/{asset}/{version}/
        |
        |  tools/sync_pocket.py
        |  tools/pocket_sync.json (allowlist + pinned hashes)
        v
iqoption-bot
  pocket_core/                 generated snapshot; do not hand-edit
  pocket_core/SYNC_MANIFEST.json
  data/signal_models/{asset}/{version}/   imported model package
  data/models/{asset}/signal_model.json   generated paper-only manifest
  tools/pocket_sync.json
  tools/sync_pocket.py
  iqoption_bot/engines/        IQ-owned adapters
```

Pocket Auto is the upstream source for `pocket_core`. IQ does not import or run Pocket's `runner.py`, and IQ-owned code does not live in a root-level `engines` package.

## Source Config

`tools/pocket_sync.json` is the tracked pin. It declares:

- `sync_schema_version` and `concepts_version`
- the `pocket_core` namespace
- the import map used to rewrite Pocket imports
- forbidden imports that must never enter the snapshot
- runtime dependency names for the vendored tree
- generated empty `__init__.py` targets
- every vendored source file with its `sha256`
- a `models` section with the package asset, version, source directory, target directory, generated manifest path, and pinned file hashes

The sync verifies every pinned hash before writing. A Pocket change therefore requires a deliberate `--refresh` and review; it cannot silently change the vendored tree or a model package.

## Target Manifest

`pocket_core/SYNC_MANIFEST.json` records:

- the concepts version
- the source commit and whether the Pocket worktree was dirty
- per-file source and target hashes
- per-model source, target, manifest hashes, and conflict state
- current conflicts

The manifest is deterministic: it contains no sync timestamp and no absolute machine path. `pocket_core/**` is forced to LF endings so the target hashes stay stable on Windows.

## Commands

Run from the IQ repository root with the IQ virtual environment:

```powershell
# Recompute code + model pins after a reviewed Pocket change
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --refresh --all

# Report code + model drift without writing
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --check --all

# Apply code + model sync
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --all

# Sync only the model package, or only pocket_core
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --models
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --core

# Overwrite locally edited vendored/model files after review
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --all --force
```

`--source` may also come from the `POCKET_AUTO_SOURCE` environment variable. The source path is a development input and is not hardcoded.

`--check --all` requires the Pocket worktree to match the pinned code hashes. If Pocket has newer uncommitted feature code that is incompatible with the selected package, use `--check --models` for the model and keep the code pin at the last compatible snapshot. Do not run `--refresh --core` until a retrained package is available.

## Conflict Policy

- A missing target file is written.
- A target file that already matches the desired rewritten content is left alone.
- A target file that differs from both the desired content and the previous target hash is a local edit. The tool writes a `.incoming` file, reports a conflict, and exits nonzero.
- `--force` overwrites the local edit and removes the stale `.incoming` file.
- Model files (`metadata.json`, `directional_60s.joblib`, `filter.joblib`) and the generated manifest follow the same conflict policy.
- Pocket `sessions/` are never copied; IQ paper session archives stay under the imported package's own `sessions/` directory.
- `.incoming` files are ignored by git.

## Rules

- Do not hand-edit `pocket_core/` or the imported model package. Change Pocket or the allowlist and re-sync.
- Imported model manifests are paper-only; do not set `promotion_scope: "live"` without a separate review.
- Keep IQ-specific behavior in `iqoption_bot/engines/`.
- Do not add root-level `engines/`; it would shadow Pocket's package name.
- Run the focused sync tests and the documentation checker after changing the sync system.

## Validation

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_sync_pocket -v
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --check --models
.\.venv\Scripts\python.exe runner.py check
.\.venv\Scripts\python.exe -c "import importlib, pkgutil, pocket_core; [importlib.import_module(m.name) for m in pkgutil.walk_packages(pocket_core.__path__, pocket_core.__name__ + '.')]; print('pocket_core import ok')"
.\.venv\Scripts\python.exe tools\check_docs.py
```

Use `--check --all` when the Pocket worktree is clean and matches the pinned compatible snapshot.

## Key Files

- `tools/pocket_sync.json` — allowlist, import map, model package pins, and source hashes
- `tools/sync_pocket.py` — sync, rewrite, model copy, conflict detection, and manifest writer
- `pocket_core/SYNC_MANIFEST.json` — generated code and model snapshot record
- `data/models/{asset}/signal_model.json` — generated paper-only trained manifest
- `tests/test_sync_pocket.py` — focused unit tests with a fake Pocket source

## Related Documentation

- [Tick Runtime Rebuild](../planning/tick-runtime-rebuild.md) — the runtime rebuild and later integration phases
- [Agent Guide](../../AGENTS.md) — source of truth for repository rules
