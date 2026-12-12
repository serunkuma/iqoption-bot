# Paper Runtime and Engines

Status: Current

## Overview

The first runnable IQ lane is paper-only and trades `BTCUSD_otc` with the vendored `pocket_core` event engine and a Pocket-trained event package. IQ owns the receiver wiring, asset identity, run storage, paper execution, settlement, and telemetry. `pocket_core` remains a generated snapshot and is never hand-edited.

The first package is `data/signal_models/BTCUSD_otc/v8h_pool9_entry30_push` (pooled; BTCUSD is one of its assets). It is imported as paper-only and is not approved for live use. The Pocket source directory for this version has been removed; IQ keeps the pinned vendored copy and the sync verifies its target hashes when the source is absent.

## Package Boundary

```text
pocket_core/                    vendored data + event model
iqoption_bot/engines/           IQ-owned adapters
  market/                       receiver -> TickData feed
  signal/                       calibration, package preflight, event runtime
  execution/                    execution interface, paper engine, settlement
  risk/                         fixed stake
  storage/                      run store, journals, candidate ledger wiring
  telemetry/                    heartbeat and event lines
runner.py                       paper, check, asset-discover, replay
settings.json                   paper asset, stake/payout, receiver, storage
config/event_driven.btcusd.paper.json   trained-mode calibration overlay
```

There is no root-level `engines/` package and no runtime import of Pocket's `core`/`engines` packages.

## Data Flow

```text
Chrome extension
  -> components/receiver.py (candle-generated frame + received_at)
  -> iqoption_bot/engines/market/ticks.py
       price = close
       asset = settings.asset.pocket_asset
       event time = received_at (not broker at)
       reject wrong active_id, bad price, missing/stale time
  -> iqoption_bot/engines/market/feed.py (bounded asyncio queue)
  -> paper execution settles any due trade first
  -> iqoption_bot/engines/signal/runtime.py
       DataEngine.on_tick -> MarketSnapshot
       CandidateLedger.on_tick
       TriggerEngine.update_from_context
       TriggerEngine.generate_signal
       expiry guard
  -> paper execution opens at most one fixed-stake trade
  -> run journals + telemetry
```

The event trigger is called directly. IQ does not add Pocket's `ModelRunner`, the arbiter, a physics projection, or a regime detector.

## Signal Runtime

`EventSignalRuntime` owns:

- `EventDrivenCalibration.load(config/event_driven.btcusd.paper.json)`; the Pocket default calibration supplies detector/decision/weights, and the IQ overlay supplies `mode: "trained"` and the manifest path.
- `DataEngine(asset, event_min_tick_size=calibration.min_tick_size(asset))`.
- `TriggerEngine(settings, calibration)`.
- `RuntimeState(run_source="paper")`, `min_candles_required=2`, and the candidate sink.
- Candle-close projection into `state.candle_buffer` for evaluation/telemetry.

No signal is expected before the snapshot and seven tick-profile candles are ready. The heartbeat exposes `snapshot_ready`, `tick_profiles_ready`, `market_ready`, `hour_control_ready`, `hour_edges_ready`, and `warmup_reason`. Warmup is live only; historical replay is a validation tool, not a production warmup.

The vendored `TriggerEngine.flush_chain` has a key-unpacking bug for `(asset, source)` state keys. `EventSignalRuntime` flushes the same pending labels safely without editing `pocket_core`.

## Paper Execution and Settlement

- One open trade, fixed `execution.stake`, required `execution.payout`, no martingale.
- Entry price is the current normalized tick price; the signal's event price is recorded separately.
- Expiry is entry event time + the signal duration (fixed 60 seconds).
- Settlement uses the first valid tick at/after expiry.
- Win/loss follows CALL above entry and PUT below entry; equal price is a draw.
- Profit is `stake * payout` on win, `-stake` on loss, `0` on draw.
- A tick beyond `execution.settlement_grace_seconds` after expiry is a `late_estimate`.
- A trade still open at shutdown is written as `unresolved`; no outcome is invented.
- The paper executor sets `state.active_trade` so the event learner defers refits and clears it after settlement.

The executor never calls the extension, a broker API, or an order endpoint.

## Storage

- `data/runs/{run_id}/run.json`, `status.json`, `signals.jsonl`, `trades.jsonl`, `ticks.jsonl`.
- `data/event_ledger/paper/{run_id}/` from the vendored `CandidateLedger`.
- `data/event_memory/paper/BTCUSD_otc/chains.jsonl` from the vendored chain store.
- `data/signal_models/BTCUSD_otc/{version}/` imported package; IQ paper session archives stay under its `sessions/`.
- `data/models/BTCUSD_otc/signal_model.json` generated paper-only trained manifest.

`data/` is local and gitignored. The sync config and `pocket_core/SYNC_MANIFEST.json` are tracked.

## Settings

`settings.json` requires:

- `asset.active_id`; discover and pin it before paper mode.
- `asset.pocket_asset`; currently `BTCUSD_otc`.
- `signal.calibration_path`; the IQ trained-mode overlay.
- `execution.stake`, `execution.payout`, and one open trade.
- Receiver host/port and storage roots.
- `telemetry.heartbeat_seconds`.

`config/event_driven.btcusd.paper.json` is intentionally small:

```json
{
  "mode": "trained",
  "trained_manifest": "data/models/BTCUSD_otc/signal_model.json"
}
```

The default `pocket_core` calibration supplies BTCUSD min tick (`0.001`), pip size (`1.0`), detector/decision bands, expiry, and chain-filter defaults.

## Commands

Run from the IQ repository root with the IQ virtual environment:

```powershell
# Sync the model package (and code when the compatible source is clean)
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --models
.\.venv\Scripts\python.exe -m tools.sync_pocket --source C:\Users\sirer\Documents\GitHub\pocket-auto-v3 --check --models

# Validate settings, calibration, and package
.\.venv\Scripts\python.exe runner.py check

# Discover the active_id; do not run alongside the paper receiver
.\.venv\Scripts\python.exe runner.py asset-discover

# Deterministic fixture replay (no browser)
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\btcusd_ticks.jsonl --data-root .tmp\paper-replay

# Live paper lane (extension + receiver)
.\.venv\Scripts\python.exe runner.py paper
```

## Validation

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_sync_pocket tests.test_settings tests.test_tick_normalization tests.test_feed tests.test_event_runtime tests.test_paper_execution tests.test_storage -v
.\.venv\Scripts\python.exe runner.py check
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\btcusd_ticks.jsonl --data-root .tmp\paper-replay
.\.venv\Scripts\python.exe tools\check_docs.py
```

## Out of Scope

- Live/demo order placement and extension order commands.
- Martingale, sequence tracking, bust budgets, and daily loss limits.
- Multi-asset rotation.
- Model training or session-archive promotion.
- Proposal models, the arbiter, and `ModelRunner`.

## Related Documentation

- [Pocket Core Sync](17_POCKET_CORE_SYNC.md) — vendored code and model package sync
- [Tick Runtime Rebuild](../planning/tick-runtime-rebuild.md) — later runtime phases
- [Agent Guide](../../AGENTS.md) — repository rules
