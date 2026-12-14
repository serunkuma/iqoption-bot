# Active Build Plan

Status: Planning

> The single active plan for IQ Option Bot. No item is complete until its acceptance check passes. Replaces the former `tick-runtime-rebuild.md`.

---

## Direction

1. **IQ Option Bot is not Pocket Auto v3.** Pocket Auto v3 is a concept donor. The donor's Data Engine and both signal engines were absorbed once into `engines/` and are owned here; see [Donor Absorption Record](../reference/DONOR_ABSORPTION.md).
2. **IQ owns what it needs to get things done:** its data, its labels, its artifacts, its training, its execution engine, and its broker API.
3. **One exclusive signal engine per run**, selected by `signal.engine`: `event_driven` or `cycle_driven`. They switch; they never stack.
4. **Both execution lanes are wired:** `paper` simulates locally; `demo` places Blitz demo orders and settles from the broker. Signal promotion is still on hold until an IQ-trained artifact exists.
5. **Blitz only, demo first.** One asset, one open trade, fixed stake, no martingale.

### What IQ owns versus borrows

| IQ owns | Borrowed as a concept |
|---|---|
| `data/history` corpus (candles + derived ticks) | Data Engine shape (candles, profiles, POC/VAH/VAL) |
| Blitz labels and outcomes | Signal Engine shape (event detection, candidates) |
| Training pipeline and `iq-artifact-v1` | Cycle phase and streak framing |
| Execution engine (paper and demo broker) | The trigger surface (`update_from_context`, `generate_signal`) |
| — | `CandidateLedger`, calibration, package inference |

**Rule:** a concept may be borrowed; the code that implements it is IQ's and is changed under review.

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
data/history  -> replay through the owned engines
              -> candidate rows: event, pinned feature vector, outcome
              -> data/event_datasets/
```

| Item | Acceptance |
|---|---|
| Candidate row format | one row per evaluated event, feature schema recorded per row |
| Blitz label | outcome at `entry + duration` (the broker sets `created + expiration_size`), with `draw` and `excluded` explicit |
| Baseline report | `python -m tools signal report` prints the bars-only cycle rule baseline and its Wilson interval |
| Export command | `python -m tools signal export` writes a columnar frame (next) |
| Parity | exported rows reconcile with the candidate ledger |

---

## Phase 3 — IQ training and artifact

| Item | Acceptance |
|---|---|
| Purged walk-forward harness | split reproducible from the manifest |
| `iq-artifact-v1` | manifest pins feature schema, engine source, label version, split, calibration |
| Model fit | one binary event filter, not a horizon router |
| Evaluation | held-out win rate against `1/(1+payout)`, reliability table |
| Loader | the artifact loads through the owned trained-mode path |

**Open investigation before coding:** read `engines/signal/event_driven/package_inference.py` and `engines/signal/cycle_driven/package_inference.py` to enumerate exactly what each trained-mode loader requires. IQ artifacts are emitted in that shape.

---

## Phase 4 — Demo execution (done) and paper returns

`runner.py paper` runs `settings.mode`: `paper` locally, `demo` through the
broker. The demo lane places at most one Blitz order per signal and settles from
`position-changed`.

| Item | Acceptance |
|---|---|
| Demo order | signal → intent journal → confirmed `option` → settlement |
| One open trade | an open position is adopted and blocks new orders |
| Payout floor | a live quote below `execution.min_payout` refuses to start or send |
| Shutdown | Ctrl+C waits for the open broker trade; `unresolved_broker` otherwise |
| Report | `report.json`/`.md`/`.html` and broker-journal reconciliation |
| Paper returns | re-enable on an IQ artifact only |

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
| Position identity | `Position.option_id` parsed from `external_id` or the nested raw event |
| Parity report | paper-vs-broker disagreement measured over many demo sessions |

See [IQ Option API](../system/19_IQ_OPTION_API.md).

---

## Cancelled

| Item | Reason |
|---|---|
| IQ-owned contracts / engine reimplementation | Was cancelled on 2026-12-12; superseded 2026-12-14 by the absorption, which made the engines IQ-owned |
| Parallel stage engine ownership | Would rebuild the donor |
| Importing new donor artifacts | IQ trains its own |

---

## Guardrails

- One process owns the bridge port `8766` at a time.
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

*Last updated: 2026-12-14*
