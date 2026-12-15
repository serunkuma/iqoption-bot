# Runtime and Entry Point

Status: Current

> `runner.py` is the only entry point. It owns process lifecycle and wiring; the bridge, engines, and storage stay independently testable.

---

## Commands

`runner.py` is the live-lane entry point. Data acquisition runs through `tools`.

| Command | Purpose | Writes |
|---|---|---|
| `runner.py paper` | Subscribe to ticks for **every configured lane**, run each lane's signal engine, execute at most one trade per asset in the configured mode | `data/runs/{run_id}/`, ledger, `data/ticks/`, payout log, report |
| `runner.py paper --seconds N` | The same run, stopped cleanly after N seconds | the same |
| `runner.py check` | Validate settings, every lane's calibration, executor, and packages | nothing |
| `runner.py asset-discover` | Print observed `active_id` identities | nothing |
| `runner.py replay` | Feed a JSONL tick fixture through the paper runtime (primary lane) | isolated `--data-root` |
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
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay
.\.venv\Scripts\python.exe runner.py paper
```

---

## `paper`

| Flag | Default | Meaning |
|---|---|---|
| `--settings` | `settings.json` | Settings path |
| `--no-tick-journal` | off | Skip the per-tick journal |
| `--seconds` | `0` | Stop cleanly after N seconds; `0` runs until interrupted |

Startup order:

1. Validate settings and every lane's calibration; resolve each lane's signal engine.
2. Create the run directory, event/signal/trade/ticks journals, candidate ledger, run log, and the shared `Portfolio`.
3. Connect the bridge and wait for the extension.
4. Build one plan per lane and open them in order: runtime, broker-history minute seed, executor (in demo/live: sync time, balance, payout floor, adopt an open position), and a tick subscription.
5. Start the heartbeat loop and one consumer task per lane.
6. On shutdown: stop ticks, let every `execution.close()` settle or mark unresolved, archive each lane, write one report, finalise `run.json`.

The lane refuses to start if the extension never connects, settings are invalid, any lane's package is invalid, a quote is below `execution.min_payout`, or an open position cannot be identified. In `paper` mode it never places a broker order.

A lane whose feed or signal loop fails is recorded in `failed_lanes` and stops; the
remaining lanes keep trading. An order failure halts the shared guard, which stops
every lane.

---

## `check`

```text
check ok: run_mode=paper adapter=paper lanes=5 max_open_trades=5 max_open_trades_per_asset=1 ...
  lane US2000_N: active_id=1473 engine=event_driven engine_mode=trained min_tick=0.01 ...
  lane XAUUSD_op: active_id=1912 engine=event_driven engine_mode=trained min_tick=0.005 ...
```

One line per lane. Exit `2` means a settings, calibration, executor, or package error. Use it as the pre-flight before `paper`. In `demo` and `live` it also prints what the run will send and on which balance.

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

Replay remaps every storage root under `--data-root`, so a replay cannot pollute a live run. It prints ticks, signals, trades, settlements, unresolved count, and the archive path. Replay uses the **primary** lane (the first entry in `assets`) and ignores the others.

Replay is a validation tool. It is not a production warmup path.

---

## Shutdown

The first SIGINT/SIGTERM sets a shared stop event. Lanes stop taking signals,
the runner waits for every open trade (bounded by the contract plus
`execution.shutdown_settle_seconds`), then writes `run.json`, a final
`status.json`, `summary.json`, and the report. The console prints the stop
reason, report paths, trades, win rate, net PnL, runtime, and the day ledger.
A second signal forces exit.

A feed with no ticks for 90s is logged as `feed_stalled` and moves the lane to
`feed_waiting`; it does not stop the run. During open market, a flat lane that
stays silent for 120s asks the owning extension tab to reload the page (with
a 300s retry cooldown, up to three attempts, then manual-recovery waiting). Open
trades are never interrupted by a reload. Reload requests are acknowledged by
the extension content script; a missing `IQ_ACK` is logged as
`page_reload_unacked` and surfaced in the popup. On tick resume the lane resets
its market history/physics and requires warm-up again. Scheduled closures use
the same wait semantics without reloads. Completed broker settlements are
drained by the heartbeat, so counters and cooldown do not wait for a tick; only
Ctrl+C/SIGTERM or fatal errors end the run.

---

## Operator Status Popup

Each heartbeat (and immediately on start) the runner builds an operator status
document (`engines/telemetry/operator.py`) and pushes it over its bridge as
`IQ_SYSTEM_STATUS`. The extension v1.2+ content script forwards it to its
background service worker, which stores it in `chrome.storage.session` and
renders it in the **IQ Bot Status** popup. Extension v1.7 requires an explicit
per-Chrome-profile **Bridge port** selection (top popup card) so each account/profile
points at its own runner port (`8766` live, `8767` gold demo); it does not auto-connect
until a port is chosen. The extension connects to `ws://127.0.0.1:<port>` so it works
on macOS IPv4-only bridges.

The popup shows:

- overall state (`WARMING UP`, `READY`, `TRADE OPEN`, `WAITING FOR FEED`,
  `MANUAL RECOVERY NEEDED`, `MARKET CLOSED`, `HALTED`, `RUNNER OFFLINE`) and
  the current blocking gate;
- warm-up progress: completed candles / 8, tick-covered candles / 7, forming
  ticks, readiness flags, and ETA;
- this-session statistics: runtime, trades opened, open trades, W/L/D, win
  rate, net P&L, balance change, staked, loss streak, last trade;
- persistent UTC-day ledger totals, labelled separately from the session;
- open trade direction, stake, payout, entry, option ID, and expiry countdown;
- feed health: page WebSocket state and last message age, extension bridge
  connection, frames forwarded, captured candle active_ids, ticks, stale ticks;
- recovery state: reload attempts, acknowledgement/error, schedule open/closed;
- recent state-transition events and an extension toolbar badge
  (`LIVE` / `OK` / `WAIT` / `ERR` / `OFF`).

The toolbar popup is the compact view. Its **Detach** button opens the same
dashboard in a normal Chrome window (`chrome.windows.create`), which can be
dragged to another virtual desktop and stays open. The window ID and bounds are
remembered in `chrome.storage.session`; clicking Detach again focuses the
existing window instead of creating a duplicate.

Session statistics live in the runner process and survive feed recovery/page
reloads; the live-day ledger persists across restarts. A draw is counted
separately and excluded from the decided win rate; open trades count as opened,
not settled.

---

## Wire Rules

1. `runner.py` may import every component; no component imports `runner`.
2. `iqoption_api/` owns the socket and the frame shapes; `engines/` consumes ticks and never opens a socket.
3. Components exchange dataclasses, never private state.
4. Every write goes under `settings.storage` or the replay `--data-root`.
5. A runtime failure in one lane stops that lane and is recorded; an order failure halts the whole account.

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
