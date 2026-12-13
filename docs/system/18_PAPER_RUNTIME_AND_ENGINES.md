# Paper Runtime and Engines

Status: Current

> **ON HOLD (2026-12-12).** Paper trading is parked until an IQ-trained artifact exists. The lane described here is implemented and runnable, but it is not the active workstream; data collection is. See [Active Build Plan](../planning/active-build-plan.md).

> The runnable lane end to end: ticks in, vendored event evaluation, at most one paper trade, journals out. No broker order is placed.

---

## Overview

`runner.py paper` starts the receiver, the event runtime, and the paper executor for one asset. The vendored engine in `pocket_core/` supplies the Data Engine and Signal Engine; IQ supplies ingestion, execution, storage, and telemetry.

---

## Package Boundary

```text
pocket_core/                    vendored Data + Signal engine (generated)
engines/
  market/                       receiver -> TickData feed
  signal/                       calibration, package preflight, event runtime
  execution/                    execution protocol, paper engine, settlement
  risk/                         fixed stake
  storage/                      run store, journals, candidate ledger wiring
  telemetry/                    heartbeat and event lines
runner.py                       paper | check | asset-discover | replay
settings.json                   asset, signal, receiver, execution, storage
config/event_driven.btcusd.paper.json   calibration overlay
```

No root-level `engines/` package. No runtime import of the donor's `core` or `engines` packages.

---

## Data Flow

```text
Chrome extension
  -> components/receiver.py        candle frame + received_at
  -> engines/market/ticks.py       price = close; time = received_at; reject bad id/price/time
  -> engines/market/feed.py        bounded asyncio queue
  -> paper execution               settle any due trade first
  -> engines/signal/runtime.py     DataEngine.on_tick -> snapshot
                                   CandidateLedger.on_tick
                                   TriggerEngine.update_from_context
                                   TriggerEngine.generate_signal
  -> paper execution               open at most one fixed-stake trade
  -> journals + telemetry
```

The trigger is called directly. IQ does not add the donor's `ModelRunner`, arbiter, physics projection, or regime detector.

---

## Calibration and the Package

Today the lane resolves an **event calibration overlay** and a **trained-mode package**:

- `signal/calibration.py` requires `mode: "trained"` and a `trained_manifest`.
- `signal/packages.py` validates the manifest, asset, `promotion_scope`, and directory.

Current overlay:

```json
{
  "mode": "trained",
  "trained_manifest": "data/models/BTCUSD_otc/signal_model.json"
}
```

**Scheduled change (A0):** switch the lane to `mode: "manual"`, which uses static weights from the vendored calibration and needs **no artifact**. That removes the dependency on a pre-existing package and lets IQ train its own models later without a stopgap.

---

## Warmup

No signal is expected before the snapshot and seven tick-profile candles are ready. The heartbeat exposes:

`snapshot_ready`, `market_ready`, `tick_profiles_ready`, `hour_control_ready`, `hour_edges_ready`, `warmup_reason`.

Warmup is **live only**. Historical replay is a validation tool, never a production warmup.

---

## Signal Runtime

`EventSignalRuntime` owns:

- the calibration overlay and resolved package,
- `DataEngine(asset, event_min_tick_size=...)`,
- `TriggerEngine(settings, calibration)`,
- `RuntimeState(run_source="paper")`, `min_candles_required=2`, and the candidate sink,
- candle-close projection into `state.candle_buffer`.
- a safe flush of pending labels; the vendored `flush_chain` has a key-unpacking bug for `(asset, source)` keys, and IQ avoids editing `pocket_core`.

---

## Paper Execution and Settlement

- One open trade, fixed `execution.stake`, required `execution.payout`, no martingale.
- Entry price is the current normalized tick; the signal price is recorded separately.
- Expiry is entry time + the signal duration (currently 60 seconds).
- Settlement uses the first valid tick at/after expiry.
- `CALL` wins above entry, `PUT` wins below; equal price is a draw.
- Profit is `stake × payout` on a win, `−stake` on a loss, `0` on a draw.
- A tick later than `execution.settlement_grace_seconds` marks `late_estimate`.
- A trade open at shutdown is `unresolved`; no outcome is invented.
- The executor sets `state.active_trade` so the learner defers refits, then clears it.

**Known inconsistency:** Blitz expiry is the wall-clock minute boundary, not `entry + 60`. Paper settlement therefore does not yet match a Blitz round. See [Execution and Resolution](14_EXECUTION_AND_RESOLUTION.md).

The executor never calls a broker API or an order endpoint.

---

## Storage

| Path | Content |
|---|---|
| `data/runs/{run_id}/run.json` | metadata, counters, readiness, archive path |
| `data/runs/{run_id}/status.json` | latest heartbeat |
| `data/runs/{run_id}/signals.jsonl` | candidate signals |
| `data/runs/{run_id}/trades.jsonl` | open/settle/unresolved |
| `data/runs/{run_id}/ticks.jsonl` | per-tick journal |
| `data/event_ledger/paper/{run_id}/` | vendored candidate ledger |
| `data/event_memory/paper/{asset}/chains.jsonl` | vendored chain memory |
| `data/signal_models/{asset}/{version}/` | package directory |
| `data/models/{asset}/signal_model.json` | generated manifest |

`data/` is local and gitignored. `pocket_core/SYNC_MANIFEST.json` is tracked.

Run-scoped tick journals are **not** a training dataset; see the [Dataset Store](../data/11_DATASET_STORE.md).

---

## Settings

Required:

- `asset.active_id` — discover and pin before running.
- `asset.symbol` — currently `BCHUSD_otc` (broker name `BCHUSD-OTC`, active_id `2148`).
- `signal.calibration_path` — the overlay.
- `execution.stake`, `execution.payout`, one open trade.
- receiver host/port and storage roots.
- `telemetry.heartbeat_seconds`.

See [Configuration](03_CONFIGURATION.md).

---

## Commands

```powershell
# Validate settings, calibration, and package
.\.venv\Scripts\python.exe runner.py check

# Discover the active_id; do not run alongside the paper receiver
.\.venv\Scripts\python.exe runner.py asset-discover

# Deterministic fixture replay (no browser)
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\btcusd_ticks.jsonl --data-root .tmp\paper-replay

# Live paper lane
.\.venv\Scripts\python.exe runner.py paper
```

---

## Validation

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_settings tests.test_receiver tests.test_tick_normalization tests.test_feed tests.test_event_runtime tests.test_paper_execution tests.test_storage -v
.\.venv\Scripts\python.exe runner.py check
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\btcusd_ticks.jsonl --data-root .tmp\paper-replay
.\.venv\Scripts\python.exe tools\check_docs.py
```

---

## Out of Scope

- Broker order placement and extension order commands.
- Martingale, sequence tracking, bust budgets, daily loss limits.
- Multi-asset rotation.
- Model training and artifact promotion.
- The donor's `ModelRunner`, arbiter, and proposal models.

---

## Related Documentation

- [Vendored Engine Sync](17_POCKET_CORE_SYNC.md)
- [Execution and Resolution](14_EXECUTION_AND_RESOLUTION.md)
- [Active Build Plan](../planning/active-build-plan.md)
- [Agent Guide](../../AGENTS.md)

---

*Last updated: 2026-12-12*
