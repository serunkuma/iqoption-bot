# Runtime and Entry Point

Status: Current

> `runner.py` is the only entry point. It owns process lifecycle and wiring; the bridge, engines, and storage stay independently testable. Account commands are the environment (`runner.py demo`, `runner.py live1`).

---

## Commands

| Command | Purpose | Writes |
|---|---|---|
| `runner.py <account>` | Subscribe to ticks for every lane, run the account's signal set, and trade normally (`demo` or `live`) | `data/runs/{run_id}/`, shared ticks, per-account ledger, report |
| `runner.py <account> --paper` | Local paper settlement using the account's lanes/risk (`mode=paper`) | same |
| `runner.py <account> --signal-only` | Journal signals/risk only; no orders; hypothetical 60s settlements; keeps account kind | same |
| `runner.py <account> --seconds N` | Stop cleanly after N seconds | same |
| `runner.py <account> --test` | Use the local gitignored full-copy `settings.test.json` | under that file's roots |
| `runner.py check <account> [--test]` | Validate settings, every lane's calibration/package, executor, playbook, and engine | nothing |
| `runner.py asset-discover <account> [--test]` | Print observed `active_id` identities on the account bridge | nothing |
| `runner.py replay <account> --input ... --data-root ... [--test]` | Replay a JSONL fixture through the paper runtime (primary lane) | isolated `--data-root` |
| `tools history_data harvest <account>` | Collect broker history by scrolling | `data/history/assets/` |
| `tools history_data status` | Summarise stored candles, derived ticks, and the live tick corpus | nothing |
| `tools trade balance|positions|quote|buy|watch|inspect <account>` | Broker account requests / orders / log inspection | per-account order journal |
| `tools martingale calc|set|show|reset [<account>]` | Ladder math or account-scoped settings state | `settings.json` / state file |
| `tools signal ...` | Signal report/dataset/train/evaluate/inspect (no account) | `data/event_datasets/`, `data/models/` |
| `tools playbook ...` | Static playbook workflow / matcher (no account) | frozen bundles, caches |
| `tools manual ...` | Decision journal / replay / compare / backtest / dataset (no account) | `data/decisions/` |
| `tools report` | Render and reconcile a run report (reads the recorded broker journal) | optional report files |
| `tools eval_trade` | Reconstruct one recorded trade or candidate | optional research outputs |

Bare `runner.py` prints the known accounts and exits `2`. Unknown accounts fail with the list of known accounts. There is no `--settings` flag, no live confirmation flag, and no `paper` subcommand.

Flags:

- `--paper` and `--signal-only` are mutually exclusive parameters on the account command. Normal trading is the default when neither is given.
- `--test` exists only on runner commands and selects `settings.test.json`; tools read `settings.json`.

```powershell
.\.venv\Scripts\python.exe runner.py check demo
.\.venv\Scripts\python.exe runner.py check live1 --test
.\.venv\Scripts\python.exe runner.py asset-discover demo --seconds 30
.\.venv\Scripts\python.exe runner.py replay demo --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay
.\.venv\Scripts\python.exe runner.py demo --paper
.\.venv\Scripts\python.exe runner.py demo --signal-only
.\.venv\Scripts\python.exe runner.py live1
```

---

## Account run

Startup order:

1. Load and validate the selected account (schema 5): pinned `balance_id`, bridge port, signal set, lane tick sizes/schedules, packages/calibration, playbook policy, and risk mode.
2. Apply runtime modifiers: `--paper` forces paper mode with the account risk; `--signal-only` keeps the account kind and sets `execution_policy=signal_only`. Replay forces paper mode.
3. Create the run directory, journals, candidate ledger, decision journal, run log, and shared `Portfolio`.
4. Connect the bridge and wait for the extension.
5. Open one plan per trading lane: runtime, live warm-start seed from recent contiguous tick-store candles (falling back to broker-history minute seed), executor (for normal `demo`/`live`: sync time, balance, payout floor, adopt an open position), and a tick subscription. A `--paper` or `--signal-only` run uses the local adapter and plain bridge client. Open one collect-only worker per `collect_only` lane: tick subscription plus shared `TickStore` writer only, with no profile, signal runtime, executor, or orders.
6. Acquire/renew the shared `CollectionLease` (`data/trade/collector.lock`; one active runner is tick-store leader, others standby and take over if the lease stale >20s), start the heartbeat loop, one consumer task per trading lane, and one collector task per collect-only lane.
7. On shutdown: stop ticks, close/flush tick stores, release the collection lease, let every `execution.close()` settle or mark unresolved, archive each trading lane, write one report, finalise `run.json`.

The lane refuses to start if the extension never connects, settings are invalid, any lane's package/calibration is invalid, a quote is below the floor, a global or per-account kill switch is present for broker modes, or an open position cannot be identified. Paper and signal-only never place a broker order.

A lane whose feed or signal loop fails is recorded in `failed_lanes` and stops; remaining lanes keep trading. An order failure halts the shared guard, which stops every lane.

---

## `check`

```text
check ok: run_mode=demo adapter=blitz_demo lanes=5 max_open_trades=5 max_open_trades_per_asset=1 stake=1 stake_mode=fixed ...
  lane US2000_N: active_id=1473 engine=event_driven engine_mode=trained min_tick=0.01 floor=0.8600 min_payout=86 ... calibration=inline:trained_v4 signal_set=trained_v4 package=v4/paper grid=tick ...
```

One line per trading lane plus one line per collect-only lane; the header reports `lanes=<trading lanes> collect_only_lanes=<collectors>`. Exit `2` means a settings, calibration, executor, package, account, or band error. `run_mode=demo` prints a demo-account warning; `run_mode=live` prints a real-money warning with the pinned balance and no loss cap. `signal_only`/`paper` lines show the local adapter policy.

---

## `asset-discover`

Subscribes to every asset the page is pushing on the account's bridge port, listens for `--seconds`, and prints per `active_id`:

```text
active_id=... count=... identity={...}
```

It binds the same bridge as the account's runner, so never run both at once.

---

## `replay`

| Flag | Default | Meaning |
|---|---|---|
| `--input` | required | JSONL tick fixture |
| `--data-root` | required | Isolated data root |
| `--test` | off | Select `settings.test.json` |

Replay remaps every storage root under `--data-root`, forces paper mode, and uses the **primary** lane (first lane) and the account's signal set for that lane. It prints ticks, signals, trades, settlements, unresolved count, and the archive path. Replay is a validation tool, not a production warmup path.

---

## Shutdown

The first SIGINT/SIGTERM sets a shared stop event. The heartbeat also consumes `data/trade/STOP`, the account `data/trade/{account}.stop` marker, and an extension bridge `IQ_CONTROL stop` request (popup **Stop runner**). Lanes stop taking signals, the runner waits for every open trade (bounded by the contract plus `execution.shutdown_settle_seconds`), publishes a final stopped status, writes `run.json`, final `status.json`, `summary.json`, and the report, and closes the bridge port. The console prints stop reason, report paths, trades, win rate, net PnL, runtime, and day ledger. A second signal forces exit.

A feed with no ticks for 90s logs `feed_stalled` and moves the lane to `feed_waiting`; it does not stop the run. During open market, a flat lane silent for 120s asks the owning extension tab to reload (300s cooldown, up to three attempts, then manual-recovery waiting). Open trades are never interrupted by a reload. Missing `IQ_ACK` is logged as `page_reload_unacked`. On tick resume the lane resets market state and requires fresh warm-up. Scheduled closures use the same wait semantics without reloads. Completed settlements are drained by the heartbeat so counters/cooldown do not wait for a tick; the heartbeat also flushes all lane and collector tick stores so live ticks are durable/readable. Only Ctrl+C/SIGTERM or fatal errors end the run.

At startup `recent_live_candles` reads the same asset's tick store for the most recent 8 contiguous completed one-minute candles ending immediately before the current UTC minute and seeds the lane's real tick profiles, skipping the ~7-minute warm-up when valid. Any gap or missing day falls back to broker-seed history and standard live warm-up. Collect-only lanes never require profiles and run no signal/execution engines.

---

## Operator Status Popup

Each heartbeat (and on start) the runner builds an operator status document (`engines/telemetry/operator.py`) and pushes `IQ_SYSTEM_STATUS` over the bridge. The extension content script forwards it to its background worker and the **IQ Bot Status** popup. Extension v1.10 requires an explicit per-Chrome-profile **Bridge port** selection (top popup card; `live` 8766, `tournament1` 8767, `tournament2` 8768, `tournament3` 8769, `demo` 8777), does not auto-connect until a port is chosen, and connects to `ws://127.0.0.1:<port>` for macOS IPv4-only bridges.

The heartbeat includes runner identity (`pid`, `port`, `account`, `account_kind`, `signal_set`, `stake_mode`, `started_at`, `run_id`), collector lane status (`collectors[]`: symbol, active_id, status, ticks, written, skipped, last_tick_age_seconds), and collection lease state (`collection`: leader/standby, owner account/port/pid/run_id, stale_after_seconds). The popup shows a **Runner process** card with that identity, heartbeat age/stale state, distinct `NO RUNNER LISTENING` / `BRIDGE CONNECTED / NO RUNNER` / `RUNNER OFFLINE` states, and a **Stop runner** button that sends `IQ_CONTROL stop` over the bridge. A **Data collection** card shows whether this runner is the tick-store writer or standby plus each collector lane's status, ticks, written count, and last-tick age. The popup also shows overall state, warm-up progress/ETA, session statistics, persistent UTC-day ledger totals, open trade countdown, feed health, recovery state, and recent events; the Detach button opens the same dashboard in a normal Chrome window. A runner process registers in `data/trade/active-runners/<port>.json` while active (including `collector` leader flag) and removes the entry on graceful exit.

Operator status carries structured halt metadata (`halt_scope`, `halt_reason`, `halt_source`, `halt_run_id`, `halted_at`, `halt_stale_previous_run`, and `blocking`). Halt text distinguishes account/coordinator halts, stale previous-run halts, lane halts, and kill switches. While halted, the status events list pins a current `trading_halted` blocker event above history, the warm-up gate line reads `Blocking: TRADING HALTED ...`, market/entries read as blocked by the halt, and older `market_ready` events are labelled data-only or shown below the active blocker. Extension v1.13 contains this popup behaviour; the bridge-port prerequisite from v1.12 is unchanged.

---

## Wire Rules

1. `runner.py` may import every component; no component imports `runner`.
2. `iqoption_api/` owns the socket and frame shapes; `engines/` consumes ticks and never opens a socket.
3. Components exchange dataclasses, never private state.
4. Every write goes under `settings.storage` or the replay `--data-root`; order records are per account, market records shared.
5. A runtime failure in one lane stops that lane and is recorded; an order failure halts the whole account.

---

## Related Documentation

- [Components](02_COMPONENTS.md)
- [Configuration](03_CONFIGURATION.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [Interfaces](04_INTERFACES.md)

---

*Last updated: 2026-12-17*
