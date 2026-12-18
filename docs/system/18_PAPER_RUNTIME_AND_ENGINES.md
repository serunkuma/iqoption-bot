# Runtime and Engines

Status: Current

> Current architecture notes for the account-based lane. No IQ-trained artifact has live-tick edge validation; signal-only/paper/demo/live accounts exist and the event engine is the active lane family.ithout an artifact. `mode: demo` now places and settles Blitz orders on the demo account; `mode: paper` stays local.

> The runnable lane end to end: ticks in, one signal engine, at most one trade, journals and a report out. Paper settles locally; demo settles from the broker.

---

## Overview

`runner.py <account>` subscribes to ticks for every configured lane, runs the
account's signal set, and executes at most one trade per asset. The account kind
selects the normal adapter (`demo` demo Blitz orders; `live` real orders on the
pinned balance). `--paper` selects local settlement with the account risk;
`--signal-only` journals signals/risk with no orders. The Data Engine and the
signal engines are ordinary IQ-owned code under `engines/`; IQ supplies
ingestion, execution, storage, and telemetry.

---

## Package Boundary

```text
iqoption_api/                   bridge, frame shapes, tick subscriptions, routing
engines/
  contracts.py                  TickData, Candle, Signal, RuntimeState
  data/                         Data Engine
  events/                       event primitives
  market/                       subscription -> TickData feed
  signal/                       calibration, package preflight, runtime, lanes
  execution/                    paper and broker engines, guard, portfolio, ledger
  reporting/                    run report and broker reconciliation
  risk/                         fixed stake
  storage/                      run store, journals, candidate ledger wiring
  telemetry/                    heartbeat, event journal, run log
runner.py                       <account> | check | asset-discover | replay
settings.json                   lanes, signal_sets, accounts, execution, playbook, storage
settings.test.json              local gitignored sandbox (--test)
config/manual/                  scoring base + pinned static profiles
config/playbooks/               active frozen v2 bundle + matcher policy (8 bands); v1 historical
```

No runtime import of the donor's `core` or `engines` packages. See [Donor Absorption Record](../reference/DONOR_ABSORPTION.md).

---

## Data Flow

```text
Chrome extension (one tab per traded asset)
  -> iqoption_api/transport.py     envelope + direction; one bridge for every tab,
                                   one client id per tab, active_id -> owner
  -> iqoption_api/ticks.py         per-asset subscription, received_at, stale guard
  -> engines/market/ticks.py       price = close; time = received_at; reject bad id/price/time
  -> engines/market/feed.py        BridgeFeed: one lane's asset -> normalized ticks
  -> engines/data/bars.py          observation grid when the lane's package pins one
                                   raw ticks -> 4 points per completed bar
  -> execution.on_tick             settle anything due (paper) / drain broker result
  -> engines/signal/runtime.py     DataEngine.on_tick -> snapshot
                                   CandidateLedger.on_tick
                                   TriggerEngine.update_from_context
                                   TriggerEngine.generate_signal
  -> execution.on_signal           paper: local fill
                                   broker: portfolio guard -> journal intent
                                           -> IQClient.buy -> confirm
                                           -> background settlement
  -> journals + telemetry + one report covering every lane
```

Every block from the subscription down is instantiated once **per lane**. The bridge,
the client, the portfolio, the guard, and the ledger are shared. The trigger is called
directly; IQ does not add the donor's `ModelRunner`, arbiter, physics projection, or
regime detector.

---

## Calibration and the Package

`engines/signal/lane.py` selects exactly one engine from `signal.engine` and
resolves its calibration:

- `event_driven` → `EventDrivenCalibration`
- `cycle_driven` → `CycleDrivenCalibration`

Rule and manual sets need **no artifact**. Trained sets resolve inline package
manifests per lane and fail closed on a missing/mismatched package or scope.
The committed trained sets are `trained_v4` (paper-scope packages per lane) and
`trained_v4_live` (live-scope packages per lane); `manual` pins one static
per-asset profile (`signal_sets.manual.profiles.<symbol>`). See
[Configuration](03_CONFIGURATION.md) and [Signal Engines](21_SIGNAL_ENGINES.md).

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

The account kind and runtime modifiers select the adapter (`demo`/`live` normal,
`--paper` local, `--signal-only` no orders). All share the one-open-trade rule
and fixed stake by default; `accounts.<name>.martingale.enabled` optionally
switches that account to its payout-aware ladder (see [Configuration](03_CONFIGURATION.md)).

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
| `data/trade/martingale-state.json` | per mode/account ladder level, loss streak, bust count (`scope: lane` keys by asset; `scope: account` shares the `ACCOUNT` key) |
| `data/event_ledger/{mode}/{run_id}/lanes/{asset}/` | per-lane working candidate ledger (`paper` or `demo`) |
| `data/event_ledger/{mode}/{run_id}/{candidates,labels}.jsonl` | merged chronological session files at shutdown |
| `data/ticks/{asset}/{UTC-day}.csv` | canonical live tick corpus (`provenance=live`) |
| `data/signal_models/{asset}/{version}/` | package directory |
| `data/models/{asset}/{version}.json` | generated trained-package manifest |

`data/` is local and gitignored.

Run-scoped tick journals are **not** a training dataset; see the [Dataset Store](../data/11_DATASET_STORE.md).

---

## Settings

Required:

- `lanes[]` — one entry per traded asset: `symbol` (identity), optional
  `active_id`, `min_tick_size`, `pip_size`, and optional `schedule`.
- `signal_sets.<name>` — engine/mode plus package manifests (trained), profile
  pointer (manual), or calibration file (rule); set-level cooldown/re-entry chain.
- `accounts.<name>` — kind, pinned `balance_id`, `bridge_port`, `signal_set`,
  stake/stake_mode, max-open caps, per-account journal/day-ledger, optional kill
  path and martingale/dynamic blocks.
- `execution` — shared payout/min-payout floor, timings, global kill switch.
- `playbook` — global matcher mode/bundle/policy including the canonical 8 bands.
- `bridge.host`, storage roots, telemetry, reporting.

The primary lane (first lane) and the selected account's signal set are what
`runner.py replay` uses; tools take the account positionally where account
state is needed.

See [Configuration](03_CONFIGURATION.md).

---

## Commands

```powershell
# Validate an account (lanes, signal set, packages, bands, executor)
.\.venv\Scripts\python.exe runner.py check demo
.\.venv\Scripts\python.exe runner.py check live1 --test

# Discover active_ids on the account bridge; do not run alongside the account
.\.venv\Scripts\python.exe runner.py asset-discover demo

# Deterministic fixture replay (no browser, always paper)
.\.venv\Scripts\python.exe runner.py replay demo --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay

# Run an account: normal trading, local paper, or signal-only
.\.venv\Scripts\python.exe runner.py demo
.\.venv\Scripts\python.exe runner.py demo --paper
.\.venv\Scripts\python.exe runner.py live1 --signal-only

# Render or regenerate a run report (reads the recorded broker journal)
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools report --run latest --write
```

---

## Validation

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_settings tests.test_ticks tests.test_tick_normalization tests.test_feed tests.test_assets tests.test_event_runtime tests.test_cycle_driven tests.test_cycle_dataset tests.test_signal_lane tests.test_signal_runtime_cycle tests.test_paper_execution tests.test_execution_blitz tests.test_full_flow tests.test_runner_demo tests.test_report tests.test_storage -v
.\.venv\Scripts\python.exe runner.py check demo
.\.venv\Scripts\python.exe runner.py replay demo --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay
.\.venv\Scripts\python.exe tools\check_docs.py
```

`tests/fixtures/us2000_5s_ticks.jsonl` is **broker 5s structure** (`provenance: broker_5s`) expanded to four ohlc4 points per bar over two hours of stored US2000:N bars. It exists to exercise the wiring and the 5s observation grid, not as observations and not as a backtest: it carries no intrabar path and no tick density. A replay whose fixture belongs to another asset exits `1` and names the rejection reason instead of reporting all zeros.

---

## Out of Scope

- A loss cap or session cap in live; the owner disabled both.
- Daily loss limits; martingale is limited to the explicit configured ladder.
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
