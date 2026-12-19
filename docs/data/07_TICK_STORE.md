# Tick Store

Status: Current

> The canonical live tick corpus. Every live paper or demo run appends normalized
> ticks to `data/ticks/{asset}/{UTC-day}.csv`; `tools signal dataset --engine
> event_driven` reads those files. Derived ticks never enter this store.

---

## Why It Exists

History from the chart is **bars, not ticks**: it has no tick density, no real
POC, and no volume. Tick-profile features exist only in the live stream, so the
event engine's training corpus has to be captured while a lane runs. The run
journal (`data/runs/{run_id}/ticks.jsonl`) answers "what happened in this
session"; this store answers "what has this asset done" and survives run pruning.

---

## Position in the Pipeline

```text
extension -> bridge -> engines/market (TickData)
                              |
                              +-> engines/signal (live decision)
                              +-> engines/storage/ticks.py -> data/ticks/{asset}/{day}.csv
                                                                       |
                                                          tools signal dataset --engine event_driven
                                                                       |
                                                             data/event_datasets/.../event.jsonl
```

The writer is `TickStore` in `engines/storage/ticks.py`. The runner creates one
per live run (`paper` or `demo`); replay writes no corpus because its input is a
fixture, not observations.

---

## File Layout and Schema

One file per asset per UTC day, appended in arrival order:

```text
data/ticks/BCHUSD_otc/2026-12-14.csv
```

| Column | Meaning |
|--------|---------|
| `received_at_ms` | Local receipt time in milliseconds (`received_at`, not the payload `at`) |
| `price` | Normalized tick price |
| `bid` | Normalized bid (falls back to `price` when absent) |
| `ask` | Normalized ask (falls back to `price` when absent) |
| `sequence` | Accepted-event sequence for the run |
| `provenance` | Always `live` |

The header is written once per file. An exact repeated
`(received_at_ms, price, bid, ask)` fingerprint inside a run is skipped and
counted; a changed price at the same millisecond is kept.

**Current capture status:** `bid` and `ask` currently fall back to `price`
because the live ingress does not yet extract true broker bid/ask. Expanded
data capture for true bid/ask/spread and volume is planned in the v5 research
context; OTC assets have no volume and `BTCUSD_op` is the only non-OTC asset
without volume. Missing volume must be stored as unavailable, never
zero-filled.

Broker 5s bars are **not** in this store. The event dataset route can build from
the stored bar corpus instead (`provenance.source=broker_5s`, grid
`synthetic_5s` in `data/history/assets/US2000_N/synthetic-5s-ticks.csv`; those rows are structure, not observations, and never carry
`provenance=live`.

---

## Reading It

- `tools history_data status` prints per-asset file and row counts next to the
  broker candle inventory.
- `engines/signal/event_driven/replay.py::read_capture_csv` accepts this schema
  (`received_at_ms`, `bid`, `ask`, optional `sequence`) as well as the older
  nanosecond capture format.
- `run.json` records `tick_store: {root, written, skipped}` for the run.

---

## Rules

1. **Only normalized live ticks.** `provenance=live` is written by this store;
   `candle_derived` rows must never be appended.
2. **One writer per asset per day.** Files are opened in append mode; two live
   lanes cannot run at once because the bridge is single-tenant.
3. **No silent repair.** A tick with a non-positive price or missing receipt
   time is skipped and counted, not rewritten.
4. **No backfill.** Ticks cannot be recovered after the fact; history stays bars.

---

## Known Gaps

| Gap | Consequence |
|-----|-------------|
| No session table | Reconnects and gaps have no explicit session identity; only `sequence` ordering inside a run |
| No volume | The payload `volume` field is not verified traded volume and is not stored; OTC assets have no volume and `BTCUSD_op` is the only non-OTC asset without volume |
| True bid/ask/spread not captured | `bid`/`ask` columns exist but currently equal `price`; true broker bid/ask capture is planned v5 expanded-data work |
| UTC-day split | A run crossing midnight UTC opens a second file |
| Single instrument | Each lane writes the configured asset only |

See [Limitations and backlog](../system/10_LIMITATIONS_AND_BACKLOG.md).

---

## Related Documentation

- [Tick stream contract](01_TICK_STREAM.md)
- [Dataset Store](11_DATASET_STORE.md)
- [Labels, payouts, and EV](06_LABELS_PAYOUTS_AND_EV.md)
- [Signal engines](../system/21_SIGNAL_ENGINES.md)

---

*Last updated: 2026-12-14*
