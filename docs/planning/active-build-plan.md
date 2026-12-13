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
| `data/history` corpus (candles + derived ticks) | Data Engine concepts (candles, profiles, POC/VAH/VAL) |
| Blitz labels and outcomes | Signal Engine concepts (detection, candidates) |
| Training pipeline and `iq-artifact-v1` | The vendored feature builder and its schema |
| Execution engine (paper, later broker) | `TickData`, `Signal`, `RuntimeState` contracts |
| — | `CandidateLedger`, calibration, package inference |

**Rule:** a concept may be reused; it is never reimplemented. `pocket_core/` is imported and left alone.

---

## Phase 1 — History collection (active)

```powershell
.\.venv\Scripts\python.exe -m tools history_data harvest
.\.venv\Scripts\python.exe -m tools history_data status
```

| Item | State |
|---|---|
| Root-level `settings.py` and `engines/` layout | done |
| `tools` CLI hub, reduced to `harvest` + `status` | done |
| Scroll capture → candles, deduped by `(start, size)` | done |
| Derived ticks, `ohlc4-v1`, provenance `candle_derived` | done |
| 5s→60s rollup validation | done |
| Asset resolution from the captured catalogue | done |

**Acceptance (met):** `unittest discover` green, `tools/check_docs.py` exits 0, `harvest` writes `data/history/assets/{asset}/candles-{size}s.csv` and `derived-ticks.csv`, `status` reports both.

**Still open:** a 5s capture session (the existing capture is 1m), and a decision on how deep to scroll.

### Removed in the simplification

| Removed | Reason |
|---|---|
| live tick capture (`record`) | history is the chosen source |
| `listen`, `mark`, `review`, `assets`, `handshake` | absorbed into `harvest` |
| `fetch`, `probe`, `merge`, `split` | scrolling already gets history; no send path |
| `iqoption_api/` package | unused; history needs no wire writes |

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
