# RUNBOOK: Operating IQ Option Bot

Status: Current

> Three runnable lanes, one command. `settings.mode: paper` simulates locally and never sends an order; `settings.mode: demo` places Blitz orders on the **demo** balance; `settings.mode: live` places real Blitz orders on the pinned real balance and requires `--i-understand-live`.

---

## Core Rules

1. **Documentation is authority.** Read `AGENTS.md` before changing or operating the system.
2. **Live is an explicit owner decision.** It is pinned to `execution.live_balance_id`, has no loss cap, and records every settlement in `data/trade/live-ledger/`. Never start it without the flag, and never widen the pin.
3. **Check the status label.** Only follow docs marked `Status: Current`.
4. **Use the virtual environment.** Never run bare `python`.
5. **Keep this runbook current** when commands or behaviour change.
6. **Treat captured data as sensitive.** Do not publish raw account or session data.

---

## Real-Money Lane

Before starting:

```powershell
# See every balance; confirm the pinned account has US dollars
.\.venv\Scripts\python.exe -m tools trade balance --settings settings.live.json

# Confirm the live quote clears the 86% floor
.\.venv\Scripts\python.exe -m tools trade quote --asset US2000_N --settings settings.live.json

# Validate the package, account, and stake without connecting
.\.venv\Scripts\python.exe runner.py check --settings settings.live.json
```

Start:

```powershell
.\.venv\Scripts\python.exe runner.py paper --settings settings.live.json --i-understand-live
```

What the lane refuses:

- a kill switch present at `data/trade/KILL`
- a balance id that is missing, demo, or holds less than one stake
- a package whose manifest is not `promotion_scope: live`
- a payout quote below `execution.min_payout`

While running: `data/runs/{run_id}/run.json` records `mode: live`, the account id, the stake, and the day-ledger snapshot. Every settlement is folded into `data/trade/live-ledger/{UTC-day}.json`; a restart reads the same file, so the day's record is never reset. There is **no daily-loss cap**: create `data/trade/KILL` to stop new orders.

---

## Data Collection (Active)

History is collected on demand: open the chart, scroll, run one command, press Ctrl+C.

### 1. Prepare

- IQ Option Traderoom open and logged in.
- The **IQ Option Tick Bridge** extension loaded (reload it in `chrome://extensions` after any extension change, then reload the page).
- The chart set to the timeframe you want (5s for detail, 1m for depth).

### 2. Harvest

```powershell
.\.venv\Scripts\python.exe -m tools history_data harvest
```

```text
capture  : ...\data\capture\20261213T093000000000Z
1. Reload the IQ Option page now (F5) so the chart requests its history.
2. Then scroll left to reach further back.
Press Ctrl+C when you have gone far enough.
```

Reloading first matters: the page requests its history on load. If the chart was already open before you started, those requests are gone.

Scroll left as far as you need. The counter confirms the page is answering. If no candles arrive within 15 seconds, the tool says so.

To keep only part of what you scrolled, add a window:

```powershell
# from Friday's close until now (the weekend gap)
.\.venv\Scripts\python.exe -m tools history_data harvest --from friday-close

# yesterday only
.\.venv\Scripts\python.exe -m tools history_data harvest --from yesterday

# the last 12 hours
.\.venv\Scripts\python.exe -m tools history_data harvest --last 12h

# an explicit range
.\.venv\Scripts\python.exe -m tools history_data harvest --from 2026-12-01 --to 2026-12-08
```

The resolved window is always printed in UTC and local time, with the percentage of it you actually captured. Bars outside the window are not stored, and nothing already stored is deleted.

### 3. Stop

Press `Ctrl+C`. Harvest then parses and stores everything:

```text
stopped  : frames=3980 candles=142
session  : 20261213T093000000000Z
frames   : 3980
requests : 65
responses: 57
candles  : BCHUSD-OTC 5s  count=2820  2026-12-10 20:21:00 -> 2026-12-12 19:30:00
derived  : 11280 ticks (ohlc4-v1)
wrote    : ...\data\history\assets\BCHUSD-OTC\candles-5s.csv
wrote    : ...\data\history\assets\BCHUSD-OTC\derived-ticks.csv (11280 rows)
```

### 4. Check what you have

```powershell
.\.venv\Scripts\python.exe -m tools history_data status
```

```text
history root : ...\data\history\assets

asset        : BCHUSD-OTC
  candles    : 5s  count=2820  2026-12-10 20:21:00 -> 2026-12-12 19:30:00  span=47h
  derived    : 11280 ticks  2026-12-10 20:21:00 -> 2026-12-12 19:30:45
```

### Re-parsing an old capture

```powershell
.\.venv\Scripts\python.exe -m tools history_data harvest --session 20261212T192931777857Z
```

Nothing is sent to the broker, so this is always safe.

---

## Execution Lane

> `settings.mode` selects the adapter. `paper` is local; `demo` sends Blitz demo orders. The cycle rule lane is the runnable signal path; the event trained lane still needs an IQ artifact.

### 1. Pre-flight

- [ ] PowerShell open in the repository root.
- [ ] Virtual environment exists and dependencies are installed.
- [ ] Git hooks installed.
- [ ] Extension loaded in Chrome.

```powershell
Test-Path .\.venv\Scripts\python.exe
.\.venv\Scripts\python.exe --version
.\.venv\Scripts\python.exe -m pip show websockets lightgbm
.\.venv\Scripts\python.exe tools\install_hooks.py --status
```

### 2. Discover the asset

Do not run this alongside the paper lane; both bind the bridge. On Windows, a bridge socket has one owner: `paper`, `trade`, and `asset-discover` are mutually exclusive.

```powershell
.\.venv\Scripts\python.exe runner.py asset-discover
```

This prints each observed `active_id` with a count and whatever identity fields the payload carried. Copy the `active_id` for your instrument into `settings.json` as `asset.active_id`. For `mode: paper`, set `execution.payout`; for `mode: demo`, set `execution.min_payout` and leave `payout` null.

`asset_names.json` is generated from the captured instrument catalogue during `history_data harvest`.

### 3. Validate

```powershell
.\.venv\Scripts\python.exe runner.py check
```

Expected output:

```text
check ok: run_mode=paper adapter=paper engine=event_driven engine_mode=trained asset=US2000_N active_id=1473 min_tick=0.01 floor=0.8600 min_payout=86 payout=0.86 kill_switch=... package=v0 scope=paper
```

For `mode: demo` the adapter is `blitz_demo` and the command prints a warning that the run will place Blitz demo orders.

A failure here means settings, calibration, executor, or the event package is wrong. Fix it before starting the lane. Exit code `2` is a settings or calibration error.

### 4. Start the lane

```powershell
.\.venv\Scripts\python.exe runner.py paper
```

Expected log lines in `paper` mode:

```text
[MODE] paper — local settlement only; no broker order is sent
[START] run=<run_id> asset=US2000_N engine=event_driven mode=paper adapter=paper calibration=...
listening on ws://127.0.0.1:8766
extension connected (1)
```

In `demo` mode the banner is `[MODE] demo - broker demo orders WILL be sent ...`.
Then open or reload the IQ Option Traderoom with the extension enabled.

For the active US 2000 lane, open the `US2000:N` chart before starting: the
extension only forwards the chart that is open. The lane logs
`observation grid ohlc4-5s-v1` and aggregates raw ticks into 5s bars before the
engine. Expect roughly 8 minutes of ticks before the profiles are ready and
about an hour before the hour-control tier is warm; no signal is expected
before then. Raw ticks are written to `data/ticks/US2000_N/{day}.csv`.

### 4b. Demo-only checks

Before switching `mode` to `demo`:

- [ ] `execution.demo_only` is `true`.
- [ ] `execution.kill_switch_path` is known; create the file to stop orders.
- [ ] `execution.min_payout` is at least the payout you are willing to take.
- [ ] `execution.stake` is the fixed amount you intend; there is no martingale.
- [ ] No position is open, or you accept that it will be adopted and settled first.

The demo lane refuses to start on a non-demo balance, a quote below the floor,
or an open position whose option id cannot be resolved. Ctrl+C during an open
trade waits for the broker settlement (bounded by the contract plus
`execution.shutdown_settle_seconds`). If it still has not settled, the trade is
written `unresolved_broker`; reconcile with `tools trade positions`.

### 5. Verify ticks

The bridge logs each accepted tick at DEBUG as `asset=... active_id=... price=... age=...`. At INFO the run reports counters instead: `feed` in `run.json` carries `accepted`, `subscription_received`, and `bridge_received`.

If nothing arrives:

| Symptom | Check |
|---|---|
| `NotConnected` at startup | Extension enabled? IQ Option page loaded? |
| Connected but no ticks | Correct `active_id`? Is the asset actually ticking? |
| `stale` counter rising | The extension replayed old frames; the 5-second guard dropped them |
| `asset_mismatch` in feed stats | The registry maps that id to a different instrument |
| Ticks arrive only for one asset | The page streams only the chart it is showing |

### 6. Confirm readiness

The heartbeat reports warmup state. The lane is not ready until:

| Field | Meaning |
|---|---|
| `snapshot_ready` | The Data Engine has a market snapshot |
| `tick_profiles_ready` | Seven live tick-profile candles exist (event engine) |
| `market_ready` | The event engine will evaluate signals |

The cycle engine needs the OHLC tier (eight completed candles plus a forming
candle), not the tick-profile tier. Warmup is **live only**. Do not replay
historical ticks to fake readiness.

### 7. Read the journals and report

```text
data/runs/{run_id}/run.json        metadata, execution config, counters, report paths
data/runs/{run_id}/status.json     latest heartbeat
data/runs/{run_id}/events.jsonl    lifecycle events
data/runs/{run_id}/signals.jsonl   one line per candidate signal
data/runs/{run_id}/trades.jsonl    open and settlement events
data/runs/{run_id}/ticks.jsonl     per-tick journal (disable with --no-tick-journal)
data/runs/{run_id}/report.json     summary and reconciliation
data/runs/{run_id}/report.md       human-readable report
data/runs/{run_id}/report.html     static report
data/runs/{run_id}/run.log         full file log
```

```powershell
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools report --run latest --write
.\.venv\Scripts\python.exe -m tools report --list
```

Run-scoped tick journals are **not** a training dataset. A dedicated dataset store is the next build target.

### 8. Stop

Press `Ctrl+C`.

On shutdown:

- Paper: any open trade is written `unresolved`; no outcome is invented.
- Demo: the lane waits for the broker settlement (bounded by the contract plus
  `execution.shutdown_settle_seconds`), then writes `unresolved_broker` if it
  still has not arrived.
- `run.json` is finalised with counters, readiness, and report paths.

A trade still open at shutdown is expected behaviour, not an error.

### 9. Deterministic replay

No browser, no bridge:

```powershell
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay
```

Replay always uses paper mode and an isolated data root. Use it to verify a code
change without waiting for the market.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `settings error` at startup | Invalid JSON, unknown key, or `mode` not `paper`/`demo` | Fix `settings.json`; see [Configuration](docs/system/03_CONFIGURATION.md) |
| `trained package manifest is missing` | The configured calibration points at a missing package | Restore the artifact or switch calibration mode |
| `paper execution requires execution.payout` | `execution.payout` is `null` in paper mode | Set the payout, or use `mode: demo` |
| `quoted payout ... below the floor` | The live demo payout is below `execution.min_payout` | Lower the floor deliberately or wait |
| `open position ... option id could not be resolved` | A position exists but its id is missing | Settle it with `tools trade positions` before starting |
| `demo_only is set but balance ... is not demo` | The page is on the real balance | Switch to the demo account |
| `active_id_not_configured` | `asset.active_id` is `null` | Run `asset-discover` and pin it |
| Port already in use | Another bridge user (`paper`, `trade`, or `asset-discover`) is running | Stop it first |
| No signals for a long time | Warmup incomplete, or thresholds are strict | Check heartbeat readiness fields |
| Paper trade never settles | No ticks after expiry | Check the feed; a late tick is marked `late_estimate` |
| Demo trade never settles | The broker has not pushed `position-changed` | The lane halts and marks `unresolved_broker`; check `tools trade positions` |

---

## Manual Demo Orders

The automated lane is `runner.py paper` with `mode: demo`. The manual tool shares
the same client and safety limits:

```powershell
.\.venv\Scripts\python.exe -m tools trade balance
.\.venv\Scripts\python.exe -m tools trade positions
.\.venv\Scripts\python.exe -m tools trade buy --asset BCHUSD_otc --direction call --dry-run
.\.venv\Scripts\python.exe -m tools trade buy --asset BCHUSD_otc --direction call --stake 1 --size 30 --watch
```

Run it only when the automated lane is stopped: both bind the bridge.

Sequence to a real-money decision (now available, still unproven):

1. Collect enough live ticks and export a dataset.
2. Train an IQ artifact and pass the validation gate.
3. Measure demo parity over many sessions.
4. Add a daily loss limit and an explicit promotion review.

The live lane currently runs without steps 2-4 completed; that is the recorded owner override.

---

## Tests and Documentation

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
.\.venv\Scripts\python.exe tools\check_docs.py
```

`check_docs.py` enforces status labels, link resolution, index reachability, and rejects stale references in `Status: Current` docs. It must exit `0`.

---

## Related Documentation

- [Execution and Resolution](docs/system/14_EXECUTION_AND_RESOLUTION.md)
- [Paper Runtime and Engines](docs/system/18_PAPER_RUNTIME_AND_ENGINES.md)
- [Logging and Reporting](docs/system/22_LOGGING_AND_REPORTING.md)
- [Configuration](docs/system/03_CONFIGURATION.md)
- [Runtime and Entry Point](docs/system/11_RUNTIME_AND_ENTRYPOINT.md)
- [Limitations and Backlog](docs/system/10_LIMITATIONS_AND_BACKLOG.md)
- [Agent Guide](AGENTS.md)

---

*Last updated: 2026-12-14*
