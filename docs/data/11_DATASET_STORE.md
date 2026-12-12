# Dataset Store

Status: Planning

> The append-only store that turns live ticks into a training corpus. It is separate from run journals because a run is a session and a dataset is an asset's history.

---

## Why It Is Separate From Runs

Today ticks are journaled per run:

```text
data/runs/{run_id}/ticks.jsonl
```

That is correct for auditing a session and wrong for training:

- It is tied to a run id, so pruning runs destroys data.
- It has no asset partitioning, no dedupe contract, and no provenance column.
- It grows as JSONL, not as columnar Parquet.

The dataset store fixes those without changing the receiver.

---

## Layout

```text
data/dataset/
├── ticks/
│   └── asset=BTCUSD_otc/
│       └── date=2026-12-12/
│           └── part-000.parquet
├── candidates/
│   └── asset=BTCUSD_otc/
│       └── date=2026-12-12/
│           └── part-000.parquet
└── MANIFEST.json
```

Partitioning by `asset` and `date` keeps appends cheap and pruning explicit. `MANIFEST.json` records schema version, row counts, and the time span per partition.

---

## Tick Row

| Column | Type | Notes |
|---|---|---|
| `asset` | string | IQ asset label |
| `active_id` | int | IQ id at capture time |
| `timestamp_ms` | int64 | From `received_at`, never the broker `at` |
| `price` | float64 | Payload `close` |
| `sequence` | int64 | Monotonic within a run |
| `provenance` | string | `live` or `broker_seed` |
| `schema_version` | int | Store schema, not feature schema |

Dedupe key: `(asset, timestamp_ms, price, sequence)`. Repeated accepted events with distinct sequences are **preserved** — that is a deliberate capture decision, not a defect.

---

## Candidate Row

One row per evaluated setup. This is the training unit.

| Column | Notes |
|---|---|
| `event_id` | Stable within a run |
| `asset` | |
| `event_time_ms` | When the Signal Engine evaluated it |
| `direction` | `call` / `put` |
| `feature_schema` | Pins the vendored feature version |
| `features` | Struct or JSON of the pinned vector |
| `context` | Snapshot digest |
| `expiry_ms` | **Blitz round boundary**, not `event + 60` |
| `outcome` | `win` / `loss` / `draw` / `excluded` |
| `exit_price` | At expiry |
| `payout` | Quoted at entry |
| `provenance` | `live` or mixed |

`outcome` must never be invented. A setup that had no valid tick at expiry is `excluded`, not a loss.

---

## Write Path

```text
receiver sink -> feed -> dataset writer -> buffered Parquet -> part-{n:03d}.parquet
```

Rules:

1. Append-only; never rewrite a closed partition.
2. Flush on a size or time threshold, whichever comes first.
3. Write to a temporary file, then rename, so a crash cannot leave a partial part.
4. Record the row count in `MANIFEST.json`.
5. Refuse to write when the schema version does not match the store.

The receiver already exposes a tick sink; the dataset writer is another sink, not a second capture path.

---

## Commands (planned)

```powershell
.\.venv\Scripts\python.exe runner.py dataset --status
.\.venv\Scripts\python.exe runner.py dataset --export --asset BTCUSD_otc --from 2026-12-01
```

`--status` prints rows, span, gaps, and dedupe counters per partition. `--export` produces a training frame with the pinned feature schema.

---

## Why It Starts Now

Historical ticks cannot be backfilled. Every trading day without the store is a day missing from the training corpus, and a model cannot be trained on data that was never written. This milestone does not depend on the broker API and can run in parallel with it.

---

## Related Documentation

- [Broker History](10_BROKER_HISTORY.md)
- [Tick Stream Contract](01_TICK_STREAM.md)
- [IQ Model Ownership](../system/20_IQ_MODEL_OWNERSHIP.md)
- [ML Pipeline](../system/08_ML_PIPELINE.md)
- [Active Build Plan](../planning/active-build-plan.md)

---

*Last updated: 2026-12-12*
