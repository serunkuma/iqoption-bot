# Dataset Store

Status: Current

> The append-only CSV store that turns live ticks into a training corpus. It is separate from run journals because a run is a session and a dataset is an asset's history.

---

## Why It Is Separate From Runs

`runner.py paper` journals ticks per run:

```text
data/runs/{run_id}/ticks.jsonl
```

That is correct for auditing a session and wrong for training:

- It is tied to a run id, so pruning runs destroys data.
- It has no dedupe contract and no provenance column.

The dataset store fixes those without changing the receiver. It is written by `tools history_data record`, which is the capture path while paper trading is parked.

---

## Layout

```text
data/history/assets/
└── BTCUSD_otc/
    ├── 2026-12-12/
    │   └── part-0000.csv
    └── BTCUSD_otc_20261201T000000Z_20261208T000000Z_ticks.csv
```

One `history` tree. Provenance is a **column**, not a folder: live ticks and broker-sourced rows share the layout and stay distinguishable.

`data/event_datasets/` holds derived training frames (columnar). It is written later by the export/training tool, never by the recorder.

---

## Format

CSV, because capture should be inspectable: open it in Excel, grep it, diff it. The columnar copy for training is produced at export time — CSV for the record, columnar for the math.

Header, written once per part:

```text
timestamp_ms,price,sequence,asset,active_id,provenance,run_id,schema_version
```

| Column | Type | Notes |
|---|---|---|
| `timestamp_ms` | int | From `received_at`, never the broker `at` |
| `price` | float | Payload `close` |
| `sequence` | int | Monotonic within a run |
| `asset` | string | IQ asset label |
| `active_id` | string | IQ id at capture time |
| `provenance` | string | `live` or `broker_seed` |
| `run_id` | string | Capture session identifier |
| `schema_version` | int | Store schema |

---

## Write Rules

1. Append-only. A part is written once and never rewritten.
2. A part is written to `part-NNNN.csv.tmp`, flushed, `fsync`ed, then renamed. A crash cannot expose a partial part.
3. Rotation at `--flush-rows` (default 10 000) or `--flush-seconds` (default 60).
4. Duplicate `(run_id, sequence)` pairs are skipped and counted.
5. Repeated accepted events with **distinct** sequences are preserved — that is a deliberate capture decision, not a defect.
6. `MANIFEST.json` records the parts and row counts per partition. A manifest failure never loses ticks.

Dedupe is scoped by `run_id` because sequence numbers restart at 1 for each process. Cross-run duplicates cannot occur: the run id is timestamp-unique and the rename is atomic.

---

## Commands

```powershell
# Capture
.\.venv\Scripts\python.exe -m tools history_data record

# Inspect
.\.venv\Scripts\python.exe -m tools history_data status
```

`status` prints the root, part count, rows, span in hours, and rows per asset.

---

## Size

CSV is roughly 5–10× larger than Parquet. At 1–5 ticks/second for one asset that is about 4–17 MB/day, so 0.4–1.5 GB over 90 days. Acceptable for capture; the training export converts to columnar once.

---

## Why It Starts Now

Historical ticks cannot be backfilled. Every trading day without capture is a day missing from the corpus. Broker history supplies candles for context; it does not supply the tick profiles that the Signal Engine computes at inference.

---

## Provenance

| Value | Meaning |
|---|---|
| `live` | Captured from the IQ tick stream |
| `broker_seed` | Retrieved from broker history |

`broker_seed` never counts as `live` for warmup, and a broker-seeded candle never masquerades as a tick profile.

---

## Related Documentation

- [Broker History](10_BROKER_HISTORY.md)
- [Tick Stream Contract](01_TICK_STREAM.md)
- [Data Pipeline](../system/07_DATA_PIPELINE.md)
- [IQ Model Ownership](../system/20_IQ_MODEL_OWNERSHIP.md)

---

*Last updated: 2026-12-12*
