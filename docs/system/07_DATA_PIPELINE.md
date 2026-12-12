# Data Pipeline

Status: Current

> Two pipelines share one tick contract: the live lane that settles paper trades now, and the dataset lane that will feed IQ-owned models. They start at the same place and diverge after normalization.

---

## Live Pipeline (runnable)

```text
IQ Option page
  -> extension (inject.js observes, content.js forwards)
  -> components/receiver.py        validate, stamp received_at, buffer, sink
  -> engines/market/ticks.py       payload -> TickData, or a rejection reason
  -> engines/market/feed.py        bounded queue
  -> engines/signal/runtime.py     Data Engine -> snapshot -> trigger
  -> engines/execution/paper.py    settle due trade, open at most one
  -> storage/journals.py           signals.jsonl, trades.jsonl, ticks.jsonl
  -> telemetry/status.py           heartbeat + event lines
```

Rejection reasons are counted, not raised: `active_id_not_configured`, `other_active_id`, `invalid_price`, `missing_received_at`, `invalid_received_at`.

---

## Dataset Pipeline (planned)

```text
receiver sink
  -> dataset writer        (same sink; no second capture path)
  -> data/dataset/ticks/asset=.../date=.../part-NNN.parquet

candidate ledger
  -> candidate export      event + pinned features + realized outcome
  -> data/dataset/candidates/...
```

The dataset writer is another sink on the existing receiver, so it cannot drift from the live feed.

See [Dataset Store](../data/11_DATASET_STORE.md).

---

## Broker History (planned)

```text
iqoption_api/history -> dedupe -> data/broker_history/{asset}/{size}.parquet
                            provenance = broker_seed
```

History never becomes `live` and never warms the signal lane. See [Broker History](../data/10_BROKER_HISTORY.md).

---

## Invariants

1. **One timestamp.** Event time is `received_at`. The broker `at` is retained as a field, never promoted.
2. **No deduplication.** Repeated accepted events keep distinct sequences; duplicates are reported, not removed.
3. **Ordering.** Ticks are consumed in arrival order; the sequence is monotonic within a run.
4. **Attribution.** Every persisted row says `live` or `broker_seed`.
5. **No lookahead.** Candle and profile construction only uses completed data.
6. **Single instrument.** The feed filters to one `active_id`.

---

## Storage Map

| Path | Content | Scope |
|---|---|---|
| `data/runs/{run_id}/run.json` | metadata, counters, readiness | run |
| `data/runs/{run_id}/status.json` | latest heartbeat | run |
| `data/runs/{run_id}/signals.jsonl` | candidate signals | run |
| `data/runs/{run_id}/trades.jsonl` | open/settle events | run |
| `data/runs/{run_id}/ticks.jsonl` | per-tick journal | run |
| `data/event_ledger/paper/{run_id}/` | vendored candidate ledger | run |
| `data/event_memory/paper/{asset}/chains.jsonl` | vendored chain memory | asset |
| `data/dataset/` | training corpus | asset (planned) |
| `data/broker_history/` | fetched candles | asset (planned) |

---

## Why the Separation Matters

A run journal answers "what happened in this session". A dataset answers "what has this asset done". Mixing them means pruning runs destroys training data, which is unrecoverable because ticks cannot be backfilled.

---

## Related Documentation

- [Tick Stream Contract](../data/01_TICK_STREAM.md)
- [Dataset Store](../data/11_DATASET_STORE.md)
- [Broker History](../data/10_BROKER_HISTORY.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)

---

*Last updated: 2026-12-12*
