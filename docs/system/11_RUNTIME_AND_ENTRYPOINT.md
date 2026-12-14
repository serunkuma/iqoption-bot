# Runtime and Entry Point

Status: Current

> `runner.py` is the only entry point. It owns process lifecycle and wiring; the bridge, engines, and storage stay independently testable.

---

## Commands

`runner.py` is the live-lane entry point. Data acquisition runs through `tools`.

| Command | Purpose | Writes |
|---|---|---|
| `runner.py paper` | Subscribe to ticks, run the selected signal engine, execute at most one trade in the configured mode | `data/runs/{run_id}/`, ledger, `data/ticks/`, payout log, report |
| `runner.py check` | Validate settings, calibration, executor, and package | nothing |
| `runner.py asset-discover` | Print observed `active_id` identities | nothing |
| `runner.py replay` | Feed a JSONL tick fixture through the paper runtime | isolated `--data-root` |
| `tools history_data harvest` | Collect broker history by scrolling | `data/history/assets/` |
| `tools history_data status` | Summarise stored candles, derived ticks, and the live tick corpus | nothing |
| `tools signal report` | Bars-only cycle rule report | nothing |
| `tools signal dataset` | Build a cycle (bars) or event (ticks) dataset | `data/event_datasets/` |
| `tools signal train` | Train a cycle or event package and write its manifest | `data/models/`, manifest |
| `tools signal evaluate` | Score a trained event package on a dataset | nothing |
| `tools signal inspect` | Print a package manifest | nothing |
| `tools report` | Render and reconcile a run report | optional report files |

Global flags:

| Flag | Default | Meaning |
|---|---|---|
| `--settings` | `settings.json` | Settings path |
| `--log-level` | `INFO` | Log level |

```powershell
.\.venv\Scripts\python.exe runner.py check
.\.venv\Scripts\python.exe runner.py asset-discover --seconds 30
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\bchusd_otc_derived_60s.jsonl --data-root .tmp\paper-replay
.\.venv\Scripts\python.exe runner.py paper
```

---

## `paper`

| Flag | Default | Meaning |
|---|---|---|
| `--settings` | `settings.json` | Settings path |
| `--no-tick-journal` | off | Skip the per-tick journal |

Startup order:

1. Validate settings and calibration; resolve the selected signal engine.
2. Create the run directory, event/signal/trade/ticks journals, candidate ledger, runtime, and run log.
3. Connect the bridge and wait for the extension.
4. Build the executor from `mode`: paper, or demo (sync time, demo balance, payout floor, adopt an open position).
5. Subscribe to the configured asset (`BridgeFeed.open`).
6. Start the heartbeat loop and the consumer loop.
7. On shutdown: stop ticks, let `execution.close()` settle or mark unresolved, archive the session, write the report, finalise `run.json`.

The lane refuses to start if the extension never connects, settings are invalid, the package is invalid, the quote is below `execution.min_payout`, or an open position cannot be identified. In `paper` mode it never places a broker order.

---

## `check`

```text
check ok: run_mode=demo adapter=blitz_demo engine=cycle_driven engine_mode=rule asset=BCHUSD_otc active_id=2148 min_tick=... min_payout=85 kill_switch=... package=none
```

Exit `2` means a settings, calibration, executor, or package error. Use it as the pre-flight before `paper`. In `demo` mode it also prints a warning that the run will place Blitz demo orders.

---

## `asset-discover`

Subscribes to every asset the page is pushing, listens for `--seconds`, and prints per `active_id`:

```text
active_id=... count=... identity={...}
```

It binds the same bridge as `paper`, so never run both at once. Copy the id into `settings.json`.

---

## `replay`

| Flag | Default | Meaning |
|---|---|---|
| `--input` | required | JSONL tick fixture |
| `--data-root` | required | Isolated data root |
| `--settings` | `settings.json` | Settings path |

Replay remaps every storage root under `--data-root`, so a replay cannot pollute a live run. It prints ticks, signals, trades, settlements, unresolved count, and the archive path.

Replay is a validation tool. It is not a production warmup path.

---

## Wire Rules

1. `runner.py` may import every component; no component imports `runner`.
2. `iqoption_api/` owns the socket and the frame shapes; `engines/` consumes ticks and never opens a socket.
3. Components exchange dataclasses, never private state.
4. Every write goes under `settings.storage` or the replay `--data-root`.
5. A failure in one task cancels the others and finalises the run.

---

## Planned Commands

| Command | Purpose | Milestone |
|---|---|---|
| `history` | Fetch broker candles/ticks into the dataset | A4 |
| `dataset` | Report or export the dataset store | B1/B2 |

`tools/check_docs.py` remains the documentation entry point and is also invocable as a module.

---

## Related Documentation

- [Components](02_COMPONENTS.md)
- [Configuration](03_CONFIGURATION.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [Interfaces](04_INTERFACES.md)

---

*Last updated: 2026-12-14*
