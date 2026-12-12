# Vendored Engine Sync

Status: Current

> `pocket_core/` is a generated snapshot of the donor project's event-lane code, pinned by hash. This document covers how it is synced and what the pin means. It is a provenance record, not an architectural claim.

---

## What It Is

`pocket_core/` contains the Data Engine and Signal Engine code this repository uses, with imports rewritten into the `pocket_core` namespace. It is not installed, not fetched at runtime, and not edited by hand.

The donor project (Pocket Auto v3) is a **concept donor**. IQ Option Bot is a separate project for a different broker.

---

## Layout

```text
tools/pocket_sync.json          allowlist, rewrite rules, pinned source hashes
tools/sync_pocket.py            sync tool
pocket_core/                    generated snapshot; do not hand-edit
pocket_core/SYNC_MANIFEST.json  source commit, dirty flag, per-file hashes
```

`SYNC_MANIFEST.json` records `concepts_version` (currently `2026.12.1`), the source commit, a dirty flag, and a `source`/`source_sha256`/`target_sha256` triple per file.

---

## Sync

```powershell
# Verify the current snapshot against the pin
.\.venv\Scripts\python.exe -m tools.sync_pocket --source <donor-path> --check --core

# Re-sync core code from a clean donor checkout
.\.venv\Scripts\python.exe -m tools.sync_pocket --source <donor-path> --core

# Porcelain output for scripts
.\.venv\Scripts\python.exe -m tools.sync_pocket --source <donor-path> --check --core --porcelain
```

| Flag | Meaning |
|---|---|
| `--source` | Path to the donor checkout |
| `--target` | Target package directory (default `pocket_core`) |
| `--config` | Allowlist path (default `tools/pocket_sync.json`) |
| `--check` | Verify only; do not write |
| `--force` | Overwrite conflicting targets |
| `--refresh` | Refresh pinned source hashes after an intentional update |
| `--core` | Sync the core scope |
| `--models` | **Retired.** Model artifact import is no longer part of the plan |

`--all` remains available for core scope bundles.

---

## Rules

1. **Never hand-edit `pocket_core/`.** Change the donor or the allowlist and re-sync.
2. **Never refresh the pin casually.** A pin change invalidates every IQ model artifact that records the vendored commit.
3. **Do not import the donor's runner.** `runner.py` here owns the process.
4. **Do not make IQ config look like donor config.** Use the typed settings adapter and fail explicitly.
5. **Keep the allowlist explicit.** Every file in the snapshot is listed with a source and a hash.

---

## Model Artifacts Are Not Synced

The earlier plan imported donor-trained packages through `--models`. That is retired: IQ trains its own models on IQ data, and no donor artifact enters this repository. See [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md).

The existing `data/signal_models/` package is a pre-plan artifact used by the current trained-mode lane; it is not the future model source.

---

## Compatibility

The snapshot and any imported package share a `feature_schema` and `filter_schema` version. If the donor contains newer, incompatible feature code, do not refresh `pocket_core/` until an IQ artifact has been retrained against it.

The artifact manifest pins the schema version, so a mismatched pair fails closed instead of producing confident nonsense.

---

## Related Documentation

- [System Overview](01_OVERVIEW.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md)
- [Active Build Plan](../planning/active-build-plan.md)

---

*Last updated: 2026-12-12*
