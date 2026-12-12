# Active Build Plan

Status: Planning

> The single active plan for IQ Option Bot. No item is complete until its acceptance check passes. Replaces the former `tick-runtime-rebuild.md`.

---

## Direction

1. **IQ Option Bot is not Pocket Auto v3.** Pocket Auto v3 is a concept donor. IQ reuses the vendored engine in `pocket_core/` and never rewrites or edits it.
2. **IQ owns what it needs to get things done:** its data, its labels, its artifacts, its training, its execution engine, and its broker API.
3. **Paper trading is on hold** until an IQ-trained artifact exists. Tick collection comes first.
4. **Blitz only, demo first.** One asset, one open trade, fixed stake, no martingale.

### What IQ owns versus reuses

| IQ owns | IQ reuses |
|---|---|
| `data/history` corpus, dataset store | Data Engine concepts (candles, profiles, POC/VAH/VAL) |
| Blitz labels and outcomes | Signal Engine concepts (detection, candidates) |
| Training pipeline and `iq-artifact-v1` | The vendored feature builder and its schema |
| Execution engine (paper, later broker) | `TickData`, `Signal`, `RuntimeState` contracts |
| `iqoption_api/` broker boundary | `CandidateLedger`, calibration, package inference |

**Rule:** a concept may be reused; it is never reimplemented. `pocket_core/` is imported and left alone.

---

## Phase 1 — Data collection (active)

Paper trading is parked, so collection runs through its own tool.

```powershell
.\.venv\Scripts\python.exe -m tools history_data record
.\.venv\Scripts\python.exe -m tools history_data status
```

| Item | State |
|---|---|
| Root-level `settings.py` and `engines/` layout | done |
| `tools` CLI hub | done |
| `tools/history_data` recorder | done |
| CSV dataset store with atomic parts | done |
| Dead tests and orphaned TOML removed | done |

**Acceptance (met):** `unittest discover` green, `tools/check_docs.py` exits 0, `record` writes `data/history/{asset}/{date}/part-NNNN.csv`, `status` reports rows and span.

**Still open:** a first real capture session of meaningful length, and a decision on when to stop collecting.

### Broker history fetch (scaffolding done, frame pending)

Date-range fetching is implemented end to end except for the wire frame.

| Item | State |
|---|---|
| `resolve_range`: `--start/--end/--hours/--days`, `--max-days` | done |
| Session window: `--weekdays`, `--time-window` UTC | done |
| Pagination, pacing, timeout, max pages, anchor guard | done |
| Checkpoint, resume, coverage, merge, split by day | done |
| Storage under `data/history/assets/{asset}/` | done |
| `fetch`, `probe`, `status`, `merge`, `split` commands | done |
| `--dry-run` request plan | done |
| **Wire request frame** | **pending discovery** |

`fetch` and `probe` fail closed until `review` identifies the frame; they never invent one.

---

## Phase 2 — Dataset export (next)

```text
data/history  -> replay ticks through the vendored engines
              -> candidate rows: event, pinned feature vector, outcome
              -> data/event_datasets/
```

| Item | Acceptance |
|---|---|
| Candidate row format | one row per evaluated event, feature schema recorded per row |
| Blitz label | outcome at the wall-clock minute boundary, with `draw` and `excluded` explicit |
| Export command | `python -m tools signal export` writes a columnar frame |
| Parity | exported rows reconcile with the candidate ledger |

---

## Phase 3 — IQ training and artifact

| Item | Acceptance |
|---|---|
| Purged walk-forward harness | split reproducible from the manifest |
| `iq-artifact-v1` | manifest pins feature schema, label version, vendored commit, split, calibration |
| Model fit | one binary event filter, not a horizon router |
| Evaluation | held-out win rate against `1/(1+payout)`, reliability table |
| Loader | the artifact loads through the vendored trained-mode path |

**Open investigation before coding:** read `pocket_core/signal/event_driven/package_inference.py` and the existing `metadata.json` to enumerate exactly what the trained-mode loader requires. IQ artifacts are emitted in that shape — adapting to a contract is reuse, not a rewrite.

---

## Phase 4 — Paper returns (on hold)

Re-enable `runner.py paper` on an IQ artifact only.

| Item | Acceptance |
|---|---|
| Artifact loads | `runner.py check` passes on the IQ artifact |
| Blitz expiry | settlement uses the minute boundary, not `entry + 60` |
| Parity | paper-vs-broker disagreement measured once a broker path exists |

---

## Phase 5 — Broker API (parallel)

| Milestone | Acceptance |
|---|---|
| API skeleton, `Transport`, `FakeTransport` | unit tests, no network |
| Extension send path | a hand-sent frame appears in broker traffic |
| History probe | confirmed frames pinned as fixtures with hashes |
| History client | `data/history` rows with `broker_seed` provenance |
| Assets and quotes | payout and round boundary available |
| Blitz demo buy | at-most-once, journal-before-send, caps |
| Parity report | paper-vs-broker disagreement measured |

See [IQ Option API](../system/19_IQ_OPTION_API.md).

---

## Cancelled

| Item | Reason |
|---|---|
| Manual-mode calibration bridge | Trained mode only |
| IQ-owned contracts / engine reimplementation | Concepts are reused, not rewritten |
| Parallel stage engine ownership | Would rebuild the donor |
| Importing new donor artifacts | IQ trains its own |

---

## Guardrails

- `pocket_core/` is read-only.
- One process owns receiver port `8765` at a time.
- No broker order path before demo caps, kill switch, and journal-before-send.
- A `Current` doc never references removed code.
- Historical ticks cannot be backfilled; collection is the bottleneck.

---

## Related Documentation

- [Dataset Store](../data/11_DATASET_STORE.md)
- [Broker History](../data/10_BROKER_HISTORY.md)
- [IQ Model Ownership](../system/20_IQ_MODEL_OWNERSHIP.md)
- [Paper Runtime and Engines](../system/18_PAPER_RUNTIME_AND_ENGINES.md)
- [IQ Option API](../system/19_IQ_OPTION_API.md)

---

*Last updated: 2026-12-12*
