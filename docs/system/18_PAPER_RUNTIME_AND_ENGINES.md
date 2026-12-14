# Runtime and Engines

Status: Current

> **ON HOLD (2026-12-12) for signal promotion.** The lane is implemented and runnable; no IQ-trained artifact exists, so this is not the active research workstream. The cycle engine's rule mode runs without an artifact. `mode: demo` now places and settles Blitz orders on the demo account; `mode: paper` stays local.

> The runnable lane end to end: ticks in, one signal engine, at most one trade, journals and a report out. Paper settles locally; demo settles from the broker.

---

## Overview

`runner.py paper` subscribes to ticks, runs the selected signal engine, and
executes at most one trade for one asset. `settings.mode` selects the execution
adapter: `paper` (local settlement) or `demo` (Blitz demo orders through the
bridge). The Data Engine and the signal engines are ordinary IQ-owned code under
`engines/`; IQ supplies ingestion, execution, storage, and telemetry.

---

## Package Boundary

```text
iqoption_api/                   bridge, frame shapes, tick subscriptions
engines/
  contracts.py                  TickData, Candle, Signal, RuntimeState
  data/                         Data Engine
  events/                       event primitives
  market/                       subscription -> TickData feed
  signal/                       calibration, package preflight, runtime, lanes
  execution/                    paper and demo-broker engines, guard, settlement
  reporting/                    run report and broker reconciliation
  risk/                         fixed stake
  storage/                      run store, journals, candidate ledger wiring
  telemetry/                    heartbeat, event journal, run log
runner.py                       paper | check | asset-discover | replay
settings.json                   asset, signal, bridge, execution, storage
config/cycle_driven.bch.rule.json        cycle rule lane (bar entry)
config/event_driven.bch.manual.json      event manual lane (static weights)
```

No runtime import of the donor's `core` or `engines` packages. See [Donor Absorption Record](../reference/DONOR_ABSORPTION.md).

---

## Data Flow

```text
Chrome extension
  -> iqoption_api/transport.py     envelope + direction; one bridge for every consumer
  -> iqoption_api/ticks.py         per-asset subscription, received_at, stale guard
  -> engines/market/ticks.py       price = close; time = received_at; reject bad id/price/time
  -> engines/market/feed.py        BridgeFeed: configured asset -> normalized ticks
  -> execution.on_tick             settle anything due (paper) / drain broker result
  -> engines/signal/runtime.py     DataEngine.on_tick -> snapshot
                                   CandidateLedger.on_tick
                                   TriggerEngine.update_from_context
                                   TriggerEngine.generate_signal
  -> execution.on_signal           paper: local fill
                                   demo: guard -> journal intent -> IQClient.buy
                                         -> confirm -> background settlement
  -> journals + telemetry + report
```

The trigger is called directly. IQ does not add the donor's `ModelRunner`, arbiter, physics projection, or regime detector.

---

## Calibration and the Package

`engines/signal/lane.py` selects exactly one engine from `signal.engine` and
resolves its calibration:

- `event_driven` → `EventDrivenCalibration`
- `cycle_driven` → `CycleDrivenCalibration`

Rule and manual modes need **no artifact**. Trained modes resolve a package and
validate it before the lane starts; a missing or mismatched package fails
closed. The active configuration is:

```json
{
  "engine": "cycle_driven",
  "calibration_path": "config/cycle_driven.bch.rule.json"
}
```

The cycle rule lane uses `trigger_mode: "bar"` and a payout floor equal to the
quoted demo payout. The event lane can switch to
`config/event_driven.bch.manual.json` for a manual-mode wiring check. See
[Signal Engines](21_SIGNAL_ENGINES.md).

---

## Warmup

No signal is expected before the snapshot is warm. The readiness tiers differ by engine:

- the **event** engine needs the OHLC tier plus real tick profiles for seven completed candles (`market_ready`);
- the **cycle** engine needs the OHLC tier: eight completed candles plus a forming candle.

The heartbeat exposes:

`snapshot_ready`, `market_ready`, `tick_profiles_ready`, `hour_control_ready`, `hour_edges_ready`, `warmup_reason`.

Warmup is **live only**. Historical replay is a validation tool, never a production warmup.

---

## Signal Runtime

`SignalRuntime` owns:

- the resolved calibration and optional package,
- `DataEngine(asset, event_min_tick_size=...)`,
- the trigger built by `engines/signal/lane.py` for the selected engine,
- `RuntimeState(run_source="paper")`, `min_candles_required=2`, the payout rate, and the candidate sink,
- candle-close projection into `state.candle_buffer`,
- broker-candle warm-up seeding (`state.candle_buffer` from `data/history`) without fabricating tick profiles.

---

## Execution and Settlement

`settings.mode` selects the adapter. Both share the one-open-trade and fixed-stake
rules.

### Paper

- Required `execution.payout`; no broker order is sent.
- Entry is the current normalized tick; the signal price is recorded separately.
- Expiry is entry + the signal duration; settlement is the first valid tick
  at/after expiry.
- `CALL` wins above entry, `PUT` below; equal price is a draw.
- Profit is `stake × payout` on a win, `−stake` on a loss, `0` on a draw.
- A tick later than `execution.settlement_grace_seconds` marks `late_estimate`.
- A trade open at shutdown is `unresolved`.

### Demo broker

- Demo balance only; a non-demo balance is refused.
- The live payout is quoted at startup and refreshed; it must be at least
  `execution.min_payout`. The calibration floor is also enforced.
- The client journals intent before sending, confirms from the `option` frame,
  and never retries a `buy`. A timeout halts the lane.
- The broker's `created`/`expiry` are recorded; settlement comes from the
  broker's `position-changed`, not local ticks.
- A position open at startup is adopted and settled before new orders.
- Shutdown waits for the open broker trade, bounded by the contract plus
  `execution.shutdown_settle_seconds`; otherwise `unresolved_broker`.

See [Execution and Resolution](14_EXECUTION_AND_RESOLUTION.md).

---

## Storage

| Path | Content |
|---|---|
| `data/runs/{run_id}/run.json` | metadata, execution config, counters, readiness, report paths |
| `data/runs/{run_id}/status.json` | latest heartbeat |
| `data/runs/{run_id}/events.jsonl` | lifecycle events |
| `data/runs/{run_id}/signals.jsonl` | candidate signals |
| `data/runs/{run_id}/trades.jsonl` | open/settle/unresolved, paper and demo |
| `data/runs/{run_id}/ticks.jsonl` | per-tick journal |
| `data/runs/{run_id}/report.json` / `.md` / `.html` | generated run report |
| `data/runs/{run_id}/run.log` | full file log |
| `data/trade/orders.jsonl` | broker order journal (durable) |
| `data/event_ledger/{mode}/{run_id}/` | candidate ledger (`paper` or `demo`) |
| `data/ticks/{asset}/{UTC-day}.csv` | canonical live tick corpus (`provenance=live`) |
| `data/signal_models/{asset}/{version}/` | package directory |
| `data/models/{asset}/{version}.json` | generated trained-package manifest |

`data/` is local and gitignored.

Run-scoped tick journals are **not** a training dataset; see the [Dataset Store](../data/11_DATASET_STORE.md).

---

## Settings

Required:

- `asset.active_id` — discover and pin before running.
- `asset.symbol` — currently `BCHUSD_otc` (broker name `BCHUSD-OTC`, active_id `2148`).
- `signal.engine` — `cycle_driven` or `event_driven`.
- `signal.calibration_path` — that engine's calibration overlay.
- `execution.stake`, one open trade, and either `execution.payout` (paper) or
  `execution.min_payout` (demo).
- `execution.demo_only = true` and the kill-switch path for demo.
- bridge host/port and storage roots.
- `telemetry.heartbeat_seconds`.
- `reporting.enabled` and the Markdown/HTML switches.

See [Configuration](03_CONFIGURATION.md).

---

## Commands

```powershell
# Validate settings, calibration, and package
.\.venv\Scripts\python.exe runner.py check

# Discover the active_id; do not run alongside `paper` (one bridge)
.\.venv\Scripts\python.exe runner.py asset-discover

# Deterministic fixture replay (no browser)
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\bchusd_otc_derived_60s.jsonl --data-root .tmp\paper-replay

# Live lane; settings.mode selects paper or demo
.\.venv\Scripts\python.exe runner.py paper

# Bars-only cycle rule report (no browser, no artifact)
.\.venv\Scripts\python.exe -m tools signal report --asset BCHUSD-OTC --payout 0.86

# Render or regenerate a run report
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools report --run latest --write
```

---

## Validation

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_settings tests.test_ticks tests.test_tick_normalization tests.test_feed tests.test_assets tests.test_event_runtime tests.test_cycle_driven tests.test_cycle_dataset tests.test_signal_lane tests.test_signal_runtime_cycle tests.test_paper_execution tests.test_execution_blitz tests.test_full_flow tests.test_runner_demo tests.test_report tests.test_storage -v
.\.venv\Scripts\python.exe runner.py check
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\bchusd_otc_derived_60s.jsonl --data-root .tmp\paper-replay
.\.venv\Scripts\python.exe -m tools signal report --asset BCHUSD-OTC --payout 0.86
.\.venv\Scripts\python.exe tools\check_docs.py
```

`tests/fixtures/bchusd_otc_derived_60s.jsonl` is **derived ticks** (`provenance: candle_derived`, `ohlc4-v1`) expanded from six hours of stored 60s BCHUSD-OTC candles. It exists to exercise the wiring, not as observations and not as a backtest: it carries no intrabar path and no tick density. A replay whose fixture belongs to another asset now exits `1` and names the rejection reason instead of reporting all zeros.

---

## Out of Scope

- Real-money order placement; only the demo account is exercised.
- Martingale, sequence tracking, bust budgets, daily loss limits.
- Multi-asset rotation.
- Model training and artifact promotion.
- The donor's `ModelRunner`, arbiter, and proposal models.

---

## Related Documentation

- [Donor Absorption Record](../reference/DONOR_ABSORPTION.md)
- [Execution and Resolution](14_EXECUTION_AND_RESOLUTION.md)
- [Active Build Plan](../planning/active-build-plan.md)
- [Agent Guide](../../AGENTS.md)

---

*Last updated: 2026-12-14*
