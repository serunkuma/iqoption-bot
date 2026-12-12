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

Proposal models, `ModelRunner`, the arbiter, broker adapters, execution, reporting, Redis, and Pocket's runner are not part of this slice.

## Two-Repo Boundary

```text
pocket-auto-v3 (upstream, development input)
  core/...
  engines/data/...
  engines/signal/event_driven/...
  engines/events/...
  engines/risk/bust.py
  utils/time_provider.py
        |
        |  tools/sync_pocket.py
        |  tools/pocket_sync.json (allowlist + pinned hashes)
        v
iqoption-bot
  pocket_core/                 generated snapshot; do not hand-edit
  pocket_core/SYNC_MANIFEST.json
  tools/pocket_sync.json
  tools/sync_pocket.py
  iqoption_bot/engines/        IQ-owned adapters in later slices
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

The sync verifies every pinned hash before writing. A Pocket change therefore requires a deliberate `--refresh` and review; it cannot silently change the vendored tree.

## Target Manifest

`pocket_core/SYNC_MANIFEST.json` records:

- the concepts version
- the source commit and whether the Pocket worktree was dirty
- per-file source and target hashes
- current conflicts

The manifest is deterministic: it contains no sync timestamp and no absolute machine path. `pocket_core/**` is forced to LF endings so the target hashes stay stable on Windows.

## Commands

Run from the IQ repository root with the IQ virtual environment:

```powershell
# Recompute the pinned source hashes after a reviewed Pocket change
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --refresh

# Report what would change without writing anything
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --check

# Apply the sync
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3

# Overwrite locally edited vendored files after review
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --force
```

`--source` may also come from the `POCKET_AUTO_SOURCE` environment variable. The source path is a development input and is not hardcoded.

## Conflict Policy

- A missing target file is written.
- A target file that already matches the desired rewritten content is left alone.
- A target file that differs from both the desired content and the previous target hash is a local edit. The tool writes a `.incoming` file, reports a conflict, and exits nonzero.
- `--force` overwrites the local edit and removes the stale `.incoming` file.
- `.incoming` files are ignored by git.

## Rules

- Do not hand-edit `pocket_core/`. Change Pocket or the allowlist and re-sync.
- Keep IQ-specific behavior in `iqoption_bot/engines/` in later slices.
- Do not add root-level `engines/`; it would shadow Pocket's package name.
- Run the focused sync tests and the documentation checker after changing the sync system.

## Validation

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_sync_pocket -v
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --check
.\.venv\Scripts\python.exe -c "from pocket_core.data.engine import DataEngine; from pocket_core.signal.event_driven import TriggerEngine; from pocket_core.contracts import TickData; print('pocket_core import ok')"
.\.venv\Scripts\python.exe tools\check_docs.py
```

## Key Files

- `tools/pocket_sync.json` — allowlist, import map, and pinned source hashes
- `tools/sync_pocket.py` — sync, rewrite, conflict detection, and manifest writer
- `pocket_core/SYNC_MANIFEST.json` — generated snapshot record
- `tests/test_sync_pocket.py` — focused unit tests with a fake Pocket source

## Related Documentation

- [Tick Runtime Rebuild](../planning/tick-runtime-rebuild.md) — the runtime rebuild and later integration phases
- [Agent Guide](../../AGENTS.md) — source of truth for repository rules
