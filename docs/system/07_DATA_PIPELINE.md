# Data Pipeline

Status: Current

> The history pipeline is the active path: scroll the chart, harvest bars, derive ticks. The live paper lane still exists and is on hold.

---

## Live Pipeline (runnable)

```text
IQ Option page
  -> extension (inject.js observes, content.js forwards)
  -> iqoption_api/transport.py     one bridge: envelope, direction, 20k frame memory
  -> iqoption_api/ticks.py         per-asset subscription, received_at, stale guard
  -> engines/market/ticks.py       payload -> TickData, or a rejection reason
  -> engines/market/feed.py        BridgeFeed: configured asset -> normalized ticks
  -> engines/signal/runtime.py     Data Engine -> snapshot -> trigger
  -> engines/execution/paper.py    settle due trade, open at most one
  -> storage/journals.py           signals.jsonl, trades.jsonl, ticks.jsonl
  -> telemetry/status.py           heartbeat + event lines
```

Rejection reasons are counted, not raised: `asset_mismatch`, `asset_unresolved`, `other_active_id`, `invalid_price`, `missing_received_at`, `invalid_received_at`. The subscription filters by `active_id` first, so the latter are a second guard.

---

## History Pipeline (runnable)

```text
IQ Option chart (you scroll)
  -> extension forwards every frame to ws://127.0.0.1:<bridge.port> (default 8766)
  -> data/capture/{session}/frames.jsonl
  -> history_data harvest: pair request_id -> active_id + size
  -> data/history/assets/{asset}/candles-{size}s.csv      (broker_seed)
  -> derive ticks (ohlc4-v1)
  -> data/history/assets/{asset}/derived-ticks.csv        (candle_derived)
```

Run it with `python -m tools history_data harvest`. Nothing is sent to the broker: the page's own `get-candles` requests are recorded and parsed.

See [Dataset Store](../data/11_DATASET_STORE.md).

## Dataset Export (planned)

```text
data/history + candidate ledger
  -> candidate export    event + pinned features + realized outcome
  -> data/event_datasets/...
```

---

## Broker History (runnable)

```text
chart scroll -> capture -> harvest -> data/history/assets/{asset}/candles-{size}s.csv
                                                   derived-ticks.csv
```

Every row carries provenance: `broker_seed` for bars, `candle_derived` for reconstructed ticks. See [Broker History](../data/10_BROKER_HISTORY.md).

---

## Invariants

1. **One timestamp.** Event time is `received_at` for live ticks; bar times are the broker's own `from`/`to`.
2. **Candles are canonical.** Derived ticks are reproducible from `candles-{size}s.csv`.
3. **Ordering.** Bars are sorted by start; derived ticks by timestamp.
4. **Attribution.** Every persisted row says `broker_seed` or `candle_derived`.
5. **No lookahead.** The forming bar is dropped; only completed bars are stored.
6. **Single instrument per capture.** Each asset gets its own directory.

---

## Storage Map

| Path | Content | Scope |
|---|---|---|
| `data/runs/{run_id}/run.json` | metadata, counters, readiness | run |
| `data/runs/{run_id}/status.json` | latest heartbeat | run |
| `data/runs/{run_id}/signals.jsonl` | candidate signals | run |
| `data/runs/{run_id}/trades.jsonl` | open/settle events | run |
| `data/runs/{run_id}/ticks.jsonl` | per-tick journal | run |
| `data/event_ledger/{mode}/{run_id}/lanes/{asset}/` | per-lane working candidate ledger + labels | lane/run |
| `data/event_ledger/{mode}/{run_id}/{candidates,labels}.jsonl` | merged chronological session ledger (graceful shutdown; legacy flat runs) | run |
| `data/ticks/{asset}/{UTC-day}.csv` | canonical live ticks (`provenance=live`) | asset (runnable) |
| `data/capture/{session}/frames.jsonl` | raw browser frames | session |
| `data/history/assets/{asset}/candles-{size}s.csv` | broker bars | asset (runnable) |
| `data/history/assets/{asset}/derived-ticks.csv` | reconstructed ticks | asset (runnable) |
| `data/event_datasets/` | built event and cycle datasets | asset (runnable) |
| `data/models/{asset}/{version}.json` | trained-package manifest (asset, artifact, paper scope) | asset |
| `data/payouts/` | quoted payout history | asset |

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
