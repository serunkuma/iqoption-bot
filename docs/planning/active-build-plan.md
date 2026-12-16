# Active Build Plan

Status: Current

> The single active plan for IQ Option Bot. No item is complete until its acceptance check passes. Replaces the former `tick-runtime-rebuild.md`.

---

## Independent-system pass (done 2026-12-14)

The repository no longer needs Pocket Auto v3 for anything it does. The five
areas below were closed in one pass; each has a test or a command you can run.

| Area | What changed | Check |
|---|---|---|
| Safety | strict `positions()` parsing, adoption validation, payout-quote staleness, execution exceptions halt the lane, `--min-payout` on `tools trade buy` | `tests.test_iqoption_api`, `tests.test_execution_blitz` |
| Tick corpus | every live run appends normalized ticks to `data/ticks/{asset}/{day}.csv`; `history_data status` reports rows | `tests.test_tick_store` |
| Owned models | `tools signal dataset/train/evaluate/inspect` for both engines; manifests pin asset, artifact, feature schema, and paper scope | `tests.test_event_dataset`, `tools signal train/evaluate` |
| Architecture | `engines/runtime/` (`RunSession`, provenance), candidate ledger decoupled from signal features, donor-only contracts removed | `tests.test_architecture` |
| Event lane | chain memory deleted; decision, calibration, and package tests ported chain-free; payout floor 0.86 in both calibrations | `tests.test_event_*` |

The payout floor is **0.86** everywhere. Break-even is `1 / 1.86 = 53.76%`; any
90-day hit rate below that is a loss. No trained package has cleared the gate on
held-out live ticks.

---

## US 2000 event lane (2026-12-14)

| Item | State |
|---|---|
| Asset identity | `US2000_N` (broker `US2000:N`, active_id 1473); 5s history Dec 7-11, 2026 |
| Cleanup | donor captures, trade frames, models, and four unimported event modules removed |
| Dataset | 47,364 event samples from 532,052 synthetic ticks built from the 81,900 five-second bars (`synthetic_5s`, tick grid) |
| Training | package `v3`: `edge_rotation` (rotation events 1, 4, 5 only), artifact schema 6; trained Dec 7-10, 20,338 candidate rows, tick grid, two models on rule direction |
| Holdout | v3 `chainG` Dec 11 with placement: 508 placed (23.4/h), 60.63% win rate, CI [56.32%, 64.78%], EV +0.128, +$64.88 at $1, max losing streak 6; baseline chain none: 627 placed (28.9/h), 58.21%, +$51.90; validation folds 56.32% |
| Backtests | `data/event_datasets/US2000_N/v3_edge_rotation/` (`eval_v3_train.json`, `eval_v3_holdout.json`, `reentry_chain_grid.json`/`.md`, `backtest_summary.md`) |
| Previous | v2 full candidate universe: 812 placed (37.4/h), 52.59% win, EV -0.022; kept in `data/event_datasets/US2000_N/v2_synth_tick/` |
| Next | validate v3 chainG on live paper ticks; the Dec 11 result is one synthetic day |

The v3 holdout is above the 53.76% gate but is still one synthetic day and
inside a wide confidence interval. Paper live on real ticks is the transfer test,
not the backtest.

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
| `data/ticks` live tick corpus (training source) | Signal Engine shape (event detection, candidates) |
| Blitz labels and outcomes | Cycle phase and streak framing |
| Training pipeline and its manifest | The trigger surface (`update_from_context`, `generate_signal`) |
| Execution engine (paper and demo broker) | `CandidateLedger`, calibration, package inference |

**Rule:** a concept may be borrowed; the code that implements it is IQ's and is changed under review.

---

## Phase 1 - History collection (done)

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

## Phase 2 - Dataset export (done)

```text
data/ticks  -> event samples: event, pinned feature vector, outcome
            -> data/event_datasets/{asset}/event.jsonl
```

| Item | State |
|---|---|
| Candidate row format | done: one row per evaluated event, feature schema recorded per row |
| Blitz label | done: outcome at `entry + 60s`, `draw` and `excluded` explicit, `tie_rule=push` |
| Baseline report | done: `tools signal report` prints the bars-only cycle baseline and its Wilson interval |
| Export command | done: `tools signal dataset --engine event_driven --ticks ...` |
| Parity | done for the event route: the dataset is built from the same detector the lane runs |

---

## Phase 3 - IQ training and artifact (done, paper scope)

| Item | State |
|---|---|
| Purged walk-forward harness | done: chronological outer folds with a purge window |
| Manifest | done: `data/models/{asset}/{version}.json` pins asset, artifact, feature schema, payout, and `promotion_scope: paper` |
| Model fit | done: directional + filter package, not a horizon router |
| Evaluation | done: held-out win rate against `1/(1+payout)`, coverage, EV, AUC |
| Loader | done: `resolve_trained_package` preflights the artifact and fails closed on a mismatch |

`tools signal train` writes the artifact and the manifest; `tools signal
evaluate` scores it on a dataset. Neither is evidence of an edge.

---

## Phase 4 — Demo execution (done) and paper returns

`runner.py <account>` runs the account's signal set; `--paper` settles locally,
normal `demo`/`live` sends Blitz orders through the broker, and `--signal-only`
journals without orders. `--test` selects the local gitignored
`settings.test.json` sandbox. Accounts are schema 5 (`demo`, `live1`).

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
