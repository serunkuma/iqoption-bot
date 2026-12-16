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
- a payout quote below `execution.min_payout` while the market is open

Asset schedules are optional `asset.schedule` blocks in the settings document:
`timezone_offset_hours`, `entry_buffer_seconds`, and a `weekly` map of local
`[start, end]` windows. A scheduled closure is a wait state, not a failure:
the lane stays alive with no `feed_stalled` warning or order, entries are
blocked inside `entry_buffer_seconds` before a close, and the payout quote is
deferred if the process starts outside market hours. The run warms up again
after the market reopens. `runner.py check` prints the schedule and current
open/closed/entry status per lane.

Feed silence during open market is also non-fatal. The watchdog warns at 90s
and sets the lane to `feed_waiting`. If the extension is connected, the lane is
flat, and the silence reaches 120s, the runner asks the owning IQ Option tab
(extension v1.1+) to reload its page. Retries are rate-limited (300s cooldown,
up to 3 reloads); after that the process stays alive in manual recovery. An
open trade is never interrupted by a page reload. On tick resume, market
history and physics are reset and warm-up is required before signals. Only
Ctrl+C/SIGTERM or a fatal error ends the run; `feed_stalled` is a warning
event, not a shutdown reason.

While running: `data/runs/{run_id}/run.json` records `mode: live`, the account id, the stake, and the day-ledger snapshot. Every settlement is folded into `data/trade/live-ledger/{UTC-day}.json`; a restart reads the same file, so the day's record is never reset. There is **no daily-loss cap**: create `data/trade/KILL` to stop new orders.

### Stopping the lane

Press Ctrl+C once. The runner:

1. stops taking new signals in every lane;
2. lets an open trade settle, bounded by the contract plus `execution.shutdown_settle_seconds`;
3. closes the feed, client, journals, and tick stores;
4. writes `run.json`, `status.json`, `summary.json`, and the report;
5. prints the reason, report paths, trade count, win rate, net PnL, runtime, and the day ledger.

A second Ctrl+C forces the process to exit immediately; the trade may remain unresolved in the broker journal.

What the stop reason means:

| Reason | Meaning |
|---|---|
| `ctrl_c` / `sigterm` | A signal asked the run to stop |
| `lane_failed` | One lane failed; the others kept trading until the stop |
| `error` | Startup or a fatal lane error |
| `finished` | The lane set ended on its own |

If the console shows `feed_stalled`, the lane is waiting for ticks; it does
not stop. With the updated extension the runner asks the owning tab to reload
and resumes after warm-up. If the extension is disconnected, reload the page
or extension manually.

---

## Gold Demo Lane

`settings.demo.json` runs only the trained gold lane (`XAUUSD_op`), mode `demo`,
fixed stake **$1**, `reentry_chain: chainF`, signal cooldown 60s, and the UTC+03:00
gold schedule. It uses the paper-scope manifest `data/models/XAUUSD_op/v4.json`,
pins demo balance **`108121381`**, writes to `data/trade/gold-demo-orders.jsonl`,
and listens on bridge port **`8767`**. One bridge port belongs to one account/Chrome
profile, so this lane can run alongside the live `8766` runner.

One Chrome profile per account, one bridge port per profile. Keep the live profile on
`8766` and give the demo profile `8767`.

For reliable separation (especially on macOS, where Chrome profiles can merge), launch
one Chrome **user-data-dir** per account instead of relying on the profile picker:

```bash
# macOS
open -na "Google Chrome" --args --user-data-dir="$HOME/.iqbot/chrome-live" --no-first-run
open -na "Google Chrome" --args --user-data-dir="$HOME/.iqbot/chrome-demo" --no-first-run
```

```powershell
# Windows PowerShell
& "C:\Program Files\Google\Chrome\Application\chrome.exe" --user-data-dir="$env:USERPROFILE\.iqbot\chrome-live" --no-first-run
& "C:\Program Files\Google\Chrome\Application\chrome.exe" --user-data-dir="$env:USERPROFILE\.iqbot\chrome-demo" --no-first-run
```

Each instance has its own cookies, extension storage, and extension copy:

1. Load `chrome-extension/` (v1.7+) unpacked in both instances and reload after updates.
2. Live instance: log into the live account, open `US2000_N`, and set the popup top
   **Bridge port** card to `8766`; click **Apply**.
3. Demo instance: log into the demo account, open `XAUUSD_op`, and set the popup top
   **Bridge port** card to `8767`; click **Apply**.
   Extension v1.7 does not auto-connect until a port is selected; the popup shows
   **BRIDGE PORT NOT SET** until then.
4. The extension connects to `ws://127.0.0.1:<port>` (IPv4), so it works the same on
   macOS and Windows.

Verify the account and quote, then start:

```powershell
# Confirm demo balance 108121381 (type 4) and gold payout >= 86%
.\.venv\Scripts\python.exe -m tools trade balance --settings settings.demo.json
.\.venv\Scripts\python.exe -m tools trade quote --asset XAUUSD_op --settings settings.demo.json

# Validate package, stake, schedule, demo balance, and bridge port locally
.\.venv\Scripts\python.exe runner.py check --settings settings.demo.json

# Start the gold demo lane (XAUUSD_op chart open in the 8767 profile)
.\.venv\Scripts\python.exe runner.py paper --settings settings.demo.json
```

On macOS/Linux use `.venv/bin/python` in place of `.\.venv\Scripts\python.exe`.

---

## Manual Mode and Signal-Only (Paper)

`settings.manual.json` is the ready-to-run manual configuration: every lane
uses `config/event_driven.manual.json`, `execution.signal_only` is `true` by
default (no paper/demo/live order is sent), the manual profile registry is
active (`balanced`), and playbook `v1` runs in `shadow` mode.  Manual mode
still evaluates the shared candidate set and journals `risk_decision` rows,
but orders are suppressed.  You can copy the file and switch lanes to manual
calibration if you want paper/demo orders after reviewing signal-only output.

```powershell
# Validate manual calibrations, profiles, playbook bundle, and signal-only policy
.\.venv\Scripts\python.exe runner.py check --settings settings.manual.json

# Run all manual lanes signal-only; inspect decisions/cards offline
.\.venv\Scripts\python.exe runner.py paper --settings settings.manual.json
.\.venv\Scripts\python.exe -m tools manual journal --run latest --format md
.\.venv\Scripts\python.exe -m tools manual walk --run latest --asset US2000_N --reveal
.\.venv\Scripts\python.exe -m tools manual compare --run latest --model v4 --threshold 0.5376

# Explicit signal-only override works for trained settings too
.\.venv\Scripts\python.exe runner.py paper --signal-only
```

Important operational rules:

- `playbook.mode: shadow` only logs the matcher decision; it must not change
  order selection. `enforce` is the only mode allowed to rank candidates by
  the playbook scorecard or apply signal-conflict abstention.
- `watch` playbooks never amplify dynamic stake. In `shadow` mode they still
  do not block the underlying engine's own admission; use `enforce` to make
  watch/veto decisions block orders.
- `manual.auto_route` switches only among preloaded profiles; zero hysteresis
  is valid and was previously ignored. The active profile and registry hashes
  are journaled on every decision row.
- Signal-only execution records hypothetical settlements at the 60s horizon so
  martingale/dynamic stake sequences progress without sending orders.

---

## Data Collection (Active)

History is collected on demand: open the chart, scroll, run one command, press Ctrl+C.

### 1. Prepare

- IQ Option Traderoom open and logged in.
- The **IQ Option Tick Bridge** extension loaded (version 1.7+ includes the recovery background worker, the **IQ Bot Status** popup with Detach, and an explicit per-Chrome-profile **Bridge port** card; select the port before expecting a connection; reload it in `chrome://extensions` after any extension change, then reload the page).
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

### 2. Discover the assets

Do not run this alongside the paper lane; both bind the bridge. On Windows, a bridge socket has one owner: `paper`, `trade`, and `asset-discover` are mutually exclusive.

```powershell
.\.venv\Scripts\python.exe runner.py asset-discover --seconds 60
```

Open **every** chart you intend to trade first. Each tab forwards its own stream, so
this lists each observed `active_id` with a count and whatever identity fields the
payload carried. Copy each `active_id` into its lane in `settings.json`. For
`mode: paper`, set `execution.payout`; for `mode: demo`, set `execution.min_payout` and
leave `payout` null. Confirm the broker quotes Blitz on each instrument:

```powershell
.\.venv\Scripts\python.exe -m tools trade quote --asset XAUUSD_op
```

`asset_names.json` is generated from the captured instrument catalogue during `history_data harvest`.

### 3. Validate

```powershell
.\.venv\Scripts\python.exe runner.py check
```

Expected output:

```text
check ok: run_mode=paper adapter=paper lanes=5 max_open_trades=5 max_open_trades_per_asset=1 stake=1 payout=0.86 min_payout=86 kill_switch=...
  lane US2000_N: active_id=1473 engine=event_driven engine_mode=trained min_tick=0.01 floor=0.8600 min_payout=86 payout=0.86 stake=1 calibration=event_driven.us2000.trained.json package=v4/paper grid=tick schedule=UTC+03:00 weekly
  lane XAUUSD_op: active_id=1912 engine=event_driven engine_mode=trained min_tick=0.005 floor=0.8600 min_payout=86 payout=0.86 stake=1 calibration=event_driven.xauusd.trained.json package=v4/paper grid=tick schedule=UTC+03:00 weekly
```

One line per lane. For `mode: demo` the adapter is `blitz_demo` and the command prints a warning that the run will place Blitz demo orders.

A failure here means settings, calibration, executor, or a lane's package is wrong. Fix it before starting the lane. Exit code `2` is a settings or calibration error.

### 4. Start the lane

```powershell
.\.venv\Scripts\python.exe runner.py paper
```

For a bounded session — useful for a smoke test or a fixed window — add `--seconds`:

```powershell
.\.venv\Scripts\python.exe runner.py paper --seconds 600
```

The run stops cleanly after that many seconds: open trades settle, journals flush, the report and `summary.json` are written, and the metrics print. The reason is recorded as `shutdown_reason: duration`.

Expected log lines in `paper` mode:

```text
[MODE] paper — local settlement only; no broker order is sent
[START] run=<run_id> lanes=US2000_N,XAUUSD_op,USSPX500_N,USOUSD_op,DXY mode=paper adapter=paper max_open=5 per_asset=1
[LANE] US2000_N engine=event_driven grid=close-5s-v1 seed=75 calibration=...
[LANE] XAUUSD_op engine=event_driven grid=tick seed=75 calibration=...
listening on ws://127.0.0.1:8766
extension connected (client=1, 1 total)
extension connected (client=2, 2 total)
```

In `demo` mode the banner is `[MODE] demo - broker demo orders WILL be sent ...`.
Then open or reload the IQ Option Traderoom with the extension enabled.

For the configured lanes, open **one chart per asset** before starting: the
extension only forwards the chart that is open in each tab, and each lane subscribes
to its own `active_id`. The US 2000 and gold lanes run trained v4 packages on the
tick grid; the remaining manual lanes (`USSPX500_N`, `USOUSD_op`, `DXY`) also run on ticks.
Raw ticks are written to `data/ticks/{asset}/{day}.csv`, one file per lane.

Warm-up is wall clock, not tick count. Measured on five live charts at roughly one
tick per second per asset:

| Tier | Needs | Realistically |
|---|---|---|
| `snapshot_ready` / `market_ready` | a market snapshot | seconds |
| `tick_profiles_ready` | 7 completed 1-minute candles | **~7 minutes** — no signal exists before this |
| `hour_control_ready` / `hour_edges_ready` | retained flags; no longer gate the event engine | unused |

So a bounded run shorter than about eight minutes produces ticks and stores but
**zero signals**. That is warm-up, not a fault. Warm-up is live only: never replay
historical ticks to fake readiness.

The `-op` and `:N` instruments only stream during exchange hours. Outside them, swap
the lane's symbol for its `-OTC` twin (a settings edit, not a code change) and check
that the twin's tick size is in the calibration overlay.

### 4b. Demo-only checks

Before switching `mode` to `demo`:

- [ ] `execution.demo_only` is `true`.
- [ ] `execution.kill_switch_path` is known; create the file to stop orders.
- [ ] `execution.min_payout` is at least the payout you are willing to take.
- [ ] `execution.stake` is the fixed amount you intend, or run `tools martingale calc` / `set` and verify the ladder, `max_level`, and full exposure before enabling martingale.
- [ ] `execution.max_open_trades` and `execution.max_open_trades_per_asset` are what you accept.
- [ ] No position is open, or you accept that it will be adopted and settled first.
- [ ] Every configured chart is open in its own tab.
- [ ] `tools trade quote --asset <symbol>` returns a payout at or above the floor for each lane.

The lane refuses to start on a non-demo balance, a quote below the floor, or an open
position whose option id cannot be resolved. Ctrl+C during an open trade waits for the
broker settlement of every lane (bounded by the contract plus
`execution.shutdown_settle_seconds`). If it still has not settled, the trade is
written `unresolved_broker`; reconcile with `tools trade positions`.

### 5. Verify ticks

The bridge logs each accepted tick at DEBUG as `asset=... active_id=... price=... age=...`. At INFO the run reports counters instead: each lane's `feed` in `run.json` carries `accepted`, `subscription_received`, and `bridge_received`.

If nothing arrives:

| Symptom | Check |
|---|---|
| `NotConnected` at startup | Extension enabled? IQ Option page loaded? |
| Connected but no ticks | Correct `active_id`? Is the asset actually ticking? |
| `stale` counter rising | The extension replayed old frames; the 5-second guard dropped them |
| `asset_mismatch` in feed stats | The registry maps that id to a different instrument |
| Ticks arrive only for some assets | Each lane needs its own open chart; the page streams only what it shows |
| A lane shows `ticks=0` while others tick | That chart is closed, the `-op`/`:N` session has not opened, or the tab is throttled. The lane shows `feed_waiting`/`stalled`; the run keeps going and requests a page reload when allowed |
| Packaged v4 has all events | The trained package now uses `candidate_policy=full` (events 1–5, rotation + continuation), logistic directional/filter models, and the last-5-tick path feature schema. Backtest data is under `data/event_datasets/US2000_N/v4_path/` (`eval_v4_*.json`, `v4_backtest_summary.json/.md`) |
| Signal cooldown | Set `signal_cooldown_seconds` in the lane calibration file (`config/event_driven.us2000.live.json`, `.trained.json`, or `.manual.json`); default is **60s**. This is separate from `execution.cooldown_seconds` in `settings.live.json` |
| Gold trained package | `XAUUSD_op` uses `config/event_driven.xauusd.trained.json` with paper manifest `data/models/XAUUSD_op/v4.json` (v4 path-feature logistic, synthetic Dec 7–11 gold corpus), `reentry_chain: chainF`, stake **$1**. Its UTC+03:00 weekly schedule is in `settings.json`; `settings.demo.json` is the one-lane gold demo document on bridge port **8767**, pinned demo balance **108121381**, journal `data/trade/gold-demo-orders.jsonl`. Set the demo profile's Bridge port to 8767 from its popup; live profile stays on 8766. Backtests and chain grid are under `data/event_datasets/XAUUSD_op/v4_path/`. No gold live manifest exists yet |
| `feed_stalled` warning or `page_reload_requested` | The page socket went silent; the extension is asked to reload the owning tab. If reloads are exhausted (`needs_manual_recovery`), reload/check the Traderoom manually |
| `page_reload_unacked` | The extension did not acknowledge the reload request — the IQ Option tab is still running old content scripts. Reload the extension in `chrome://extensions`, then refresh the Traderoom page once |
| Popup says `WARMING UP` for ~8 minutes | Normal after startup or recovery. The tick model needs 8 completed 1-minute candles and 7 tick-covered candles; the popup shows the candle count and ETA |
| Need the status on another desktop | Open the toolbar popup and click **Detach**. That opens a normal Chrome window you can drag to any virtual desktop; the toolbar popup remains the quick view |
| `the broker quoted no payout for active_id ...` at startup | One lane is not tradable right now; the run fails closed. Drop that lane or use its `-OTC` twin |
| `execution.payout ... is below the ... payout floor` | A lane's paper payout is below the calibration floor; set it at or above the floor |

Every open chart in a Chrome profile forwards to that profile's configured bridge port, so
`runner.py asset-discover` with all charts open should list every `active_id` connected to
that port. If one is missing, that chart is not streaming or its profile points at another port.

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
data/runs/{run_id}/run.json        metadata, lanes, execution config, counters, report paths
data/runs/{run_id}/status.json     latest heartbeat (with a per-lane block)
data/runs/{run_id}/events.jsonl    lifecycle events
data/runs/{run_id}/signals.jsonl   one line per candidate signal, with its asset
data/runs/{run_id}/trades.jsonl    open and settlement events, with their asset
data/runs/{run_id}/ticks.jsonl     per-tick journal (disable with --no-tick-journal)
data/runs/{run_id}/report.json     summary, per-asset breakdown, reconciliation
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

## Martingale Staking (Optional)

Martingale is **off by default**. `execution.stake` stays the fixed stake unless
`execution.martingale.enabled` is true. The ladder uses the **86% payout floor**
and can have any `max_level` (default 3); `on_bust` defaults to `reset` and
`halt_scope` defaults to `lane`.

```powershell
# Calculate a ladder (1 -> 3 -> 6 at 86%, whole-dollar ceiling)
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1

# Deeper ladder and exposure check
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1 --max-level 5
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1 --balance 8.06 --busts 10

# Write and enable/disable in a settings file (backup + atomic write)
.\.venv\Scripts\python.exe -m tools martingale set --stake 1 --settings settings.live.json --dry-run
.\.venv\Scripts\python.exe -m tools martingale set --stake 1 --max-level 5 --settings settings.live.json --enable
.\.venv\Scripts\python.exe -m tools martingale set --settings settings.live.json --disable

# Inspect config + persisted per-asset ladder state; clear a streak
.\.venv\Scripts\python.exe -m tools martingale show --settings settings.live.json
.\.venv\Scripts\python.exe -m tools martingale reset --asset US2000_N --settings settings.live.json
```

Behavior:

- Per-asset lane ladder state persists in `data/trade/martingale-state.json`;
  a win resets to level 1, a **draw stays on the same level and streak**, and a
  loss advances one level.
- A loss at `max_level` resets that asset lane to level 1 by default
  (`on_bust: "reset"`) and keeps trading. Set `on_bust: "halt"` with
  `halt_scope: "lane"` to halt only that lane (`martingale_bust_halted`), or
  `halt_scope: "account"` to halt every lane through the shared guard.
- A lane halt persists across restarts until `tools martingale reset --asset ...`
  is run; restart the runner afterwards to resume trading.
- `runner.py check` prints `martingale=off` or `ladder=... max_level=... 
  full_exposure=... max_stake=...`.
- The broker client `max_stake` is raised to the ladder maximum; each order's
  balance must cover the **current rung** or the guard refuses it.
- If the persisted level exceeds a later lowered `max_level`, startup fails
  closed; run `tools martingale reset` first.
- `--rounding cent` gives tighter ladders but fractional stakes are not yet
  broker-verified; use the default dollar rounding unless tested on demo.

---

## Investigating a Trade (`eval_trade`)

`eval_trade` reconstructs one recorded trade or candidate from **asset + local
time** using only run journals, candidate ledgers, ticks, and model artifacts.
It is read-only and offline; it never binds the bridge or sends an order.

```powershell
# trade at 10:56 local (asset schedule timezone; US 2000 = UTC+03:00)
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56"

# candidate ledger row, even when it was rejected or never traded
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:52:02" --candidate

# JSON or Markdown; --write saves both under data/research/trades
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --json
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --write

# compare with historical eval artifacts (in-sample / holdout / live)
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --compare
```

The card shows the verdict, a 180s **tick walk** narrative before the trigger,
signal receipt with chain state, logistic feature contributions, execution
audit, MFE/MAE and key ticks, 1m bars and trend context, same-trigger
candidates/counterfactuals, optional analogs, and exact evidence paths.
Naive times use the asset's schedule timezone; use `--utc` or `--tz` to
override.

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
