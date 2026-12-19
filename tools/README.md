# Tools

Single-purpose tools, dispatched from one hub:

```powershell
python -m tools <command> [args]
```

---

## runner

Inspect registered runner processes and request graceful shutdown.

```powershell
.\.venv\Scripts\python.exe -m tools runner status
.\.venv\Scripts\python.exe -m tools runner stop tournament2
.\.venv\Scripts\python.exe -m tools runner stop --all
```

`status` reads `data/trade/active-runners/<port>.json`. `stop <account>` writes
`data/trade/<account>.stop`; the runner heartbeat consumes it, settles open
trades, writes final status/report, and releases the bridge port. `stop --all`
writes the global `data/trade/STOP` marker. `KILL` remains the order-blocking
kill switch.

---

## history_data

Two commands. That's the whole tool.

```powershell
# scroll the chart, press Ctrl+C, get data (account supplies bridge host/port)
.\.venv\Scripts\python.exe -m tools history_data harvest demo

# what is stored (no account)
.\.venv\Scripts\python.exe -m tools history_data status
```

### harvest

1. Starts a listener on the account's bridge (`ws://127.0.0.1:<bridge_port>`; `demo` 8767, `live1` 8766; `--host`/`--port` override).
2. You set the chart timeframe and **scroll left**.
3. A counter shows what is arriving:

```text
frames=1240 candles=38
frames=3980 candles=142
```

4. You press `Ctrl+C`. Everything else happens automatically:

```text
session  : 20261213T093000000000Z
frames   : 2663
requests : 65
responses: 57
candles  : BCHUSD-OTC 5s  count=2820  2026-12-10 20:21:00 -> 2026-12-12 19:30:00
derived  : 11280 ticks (ohlc4-v1)
wrote    : ...\data\history\assets\BCHUSD-OTC\candles-5s.csv
wrote    : ...\data\history\assets\BCHUSD-OTC\derived-ticks.csv (11280 rows)
```

| Flag | Meaning |
|---|---|
| `--session <id\|path>` | re-parse an existing capture instead of listening |
| `--symbol <name>` | asset used to pick the right catalogue (default from settings) |
| `--from <when>` | keep only bars from this point; defaults to everything captured |
| `--to <when>` | keep only bars up to this point; defaults to now |
| `--last <duration>` | shorthand for `--from now-duration` |
| `--no-derive` | store candles only |
| `--no-validate` | skip the 5s→60s rollup check |
| `--host`, `--port` | capture listener address |

### Panning the chart (experiment)

Scrolling far back by hand is slow, so the tool can ask the extension to pan the
chart. This is an experiment: synthetic input is not trusted, and some charts
ignore it.

```powershell
.\.venv\Scripts\python.exe -m tools history_data harvest --pan-once
```

Flow: reload the page → the first candles arrive → the tool sends **one** pan →
waits `--pan-wait` seconds → reports whether new candles appeared.

```text
pan      : sent (wheel, 400px) to 1 client(s); waiting 10s for new candles
result   : pan works - 14 new candle responses after the pan
```

| Flag | Meaning |
|---|---|
| `--pan-once` | send one pan, then stop |
| `--pan-method wheel\|drag` | how the extension pans |
| `--pan-pixels` | drag distance |
| `--pan-wait` | seconds to wait for new candles |

If the result is "no new candles", try `--pan-method drag`. If both fail, the
chart ignores synthetic events and panning would need CDP input instead.

### Asking the broker directly (experiment)

Synthetic panning did not drive the WebGL chart, so the tool can send the same
`get-candles` frame the chart sends when you scroll. Read-only.

```powershell
.\.venv\Scripts\python.exe -m tools history_data harvest --request-once
```

Flow: reload the page → the first candles arrive → the tool finds the oldest
candle id for the asset → asks for the window just before it → reports.

```text
request  : active_id=2148 size=60s from_id=1197209 -> to_id=1197227 (request_id=900001)
result   : works - 19 candles  2026-12-10 20:02:00 -> 2026-12-10 20:20:00
```

| Flag | Meaning |
|---|---|
| `--request-once` | send one request, then stop |
| `--request-count` | how many bars to ask for (default 20) |
| `--request-wait` | seconds to wait for the response |

Paging is by candle `id`, not timestamp: `from_id` / `to_id` bound the window.
If the result is "no response", the broker ignored our request id and the panning
route (CDP input) is the remaining option.

### Backfill: paging backwards automatically

Once `--request-once` confirms the broker answers, the loop replaces scrolling
entirely.

```powershell
.\.venv\Scripts\python.exe -m tools history_data harvest --backfill --from friday-close
```

Reload the page, and it pages backwards on its own:

```text
backfill : BCHUSD-OTC 5s, paging below candle_id 14411530
  request 1: +20 candles, earliest 2026-12-13 10:47:35
  request 2: +20 candles, earliest 2026-12-13 10:45:55
  ...
backfill : 84 requests, 1680 candles, stop=target reached
earliest : 2026-12-11 22:00:00
```

Stop conditions, in order of what usually fires:

| Condition | Meaning |
|---|---|
| `target reached` | the earliest bar is at or before `--from` |
| `broker returned no more candles` | you have reached the start of history |
| `candle ids stopped moving` | the broker is not advancing; stop rather than loop |
| `no response` twice | the request was ignored |
| `request limit reached` | `--max-requests` (default 200) |

| Flag | Meaning |
|---|---|
| `--backfill` | page backwards automatically |
| `--request-count` | starting bars per request (default 200) |
| `--max-count` | upper bound for the adaptive batch (default 2000) |
| `--request-wait` | seconds to wait per response |
| `--max-requests` | hard stop (default 200) |
| `--pace-seconds` | pause between requests (default 0.5) |
| `--anchor-session` | seed the paging anchor from an existing capture session (when the tabs are not streaming now) |

The batch starts at `--request-count` and **doubles** each time the broker answers
in full, up to `--max-count`. If it returns fewer than asked, the size stays put —
so the loop discovers the broker's real cap instead of assuming it.

```text
backfill : US2000:N 5s, paging below candle_id 17257263, batch 200
  batch size -> 400
  batch size -> 800
  request 3: +800 candles, earliest 2026-12-09 04:12:00
```

It pages below the oldest candle id you already have, so re-running resumes
instead of re-fetching.

To backfill a named asset through the account's bridge daemon with the chart
tabs already open, pass `--symbol` with the broker asset name (for example
`US2000:N`); this routes the request to the owning tab and names the stored
asset even when the capture has no catalogue frame. If the tabs are not
streaming at the moment, `--anchor-session <capture-session>` seeds the candle-id
anchor from an earlier capture so the target window below it can still be
fetched. Request ids are per process now, so concurrent harvests do not collide.

### Capturing a trade (execution groundwork)

Trading needs one observed order, so this records a single manual demo trade and
prints the frames it produced. It sends nothing.

```powershell
.\.venv\Scripts\python.exe -m tools history_data harvest --capture-trade
```

1. reload the page when prompted
2. place **one demo trade** at minimum stake
3. the tool stops by itself a few seconds later

It prints every outgoing order request, the reply that shares its `request_id`,
and the position/order events that follow — the evidence needed to build an order
template.

| Flag | Meaning |
|---|---|
| `--capture-trade` | record one manual trade and report its frames |
| `--trade-wait` | seconds to keep listening after the order is seen |

### Time windows

`--from` and `--to` accept dates, date-times, epoch values, or names. Everything is UTC; the resolved window is printed in both zones.

| Say this | You get (UTC) |
|---|---|
| `now` | right now |
| `today`, `yesterday` | that day at 00:00 |
| `monday` … `sunday` | 00:00 of the most recent such day |
| `friday-close` | most recent Friday 22:00 |
| `12h`, `90m`, `2d` | that duration before now |
| `2026-12-12`, `2026-12-12T22:00` | literal values |

Window names work as the start of a range:

| Say this | Start (UTC) |
|---|---|
| `weekend` | most recent Saturday 00:00 |
| `week` | most recent Monday 00:00 |
| `asia` | most recent 00:00 |
| `london` | most recent 07:00 |
| `newyork` | most recent 13:00 |

```powershell
# the weekend gap, from Friday's close until now
history_data harvest --from friday-close

# only the Asia session
history_data harvest --from asia --to "today 09:00"

# a bounded window
history_data harvest --from 2026-12-01 --to 2026-12-08

# last 12 hours
history_data harvest --last 12h
```

```text
window   : 2026-12-12 00:00:00 -> 2026-12-13 09:12:30 UTC
           2026-12-12 03:00:00 -> 2026-12-13 12:12:30 local
requested: 33h 12m
captured : 59% of the requested window
```

The window filters what a run **adds**; it never deletes stored bars.

### status

```text
history root : ...\data\history\assets

asset        : BCHUSD-OTC
  candles    : 5s  count=2820  2026-12-10 20:21:00 -> 2026-12-12 19:30:00  span=47h
  derived    : 11280 ticks  2026-12-10 20:21:00 -> 2026-12-12 19:30:45
```

---

## What gets stored

```text
data/history/assets/BCHUSD-OTC/
├── candles-5s.csv          broker_seed      OHLC as the broker reported it
└── derived-ticks.csv       candle_derived   4 points per bar, ohlc4-v1
```

Folder names are sanitised for Windows — `US2000:N` is stored under `US2000_N`,
and the `asset` column keeps the real name. `status` shows the real name.

**Candles are canonical.** Everything else can be rebuilt from them, so this file is the one that matters.

Derived ticks are a compatibility view: open, high, low and close placed at 0%, 25%, 50% and 75% of the bar. That ordering is a convention, recorded in every row as `expansion=ohlc4-v1`. It is not observed path information.

Re-running `harvest` merges into the existing files and cannot duplicate rows.

---

## What is deliberately absent

| Not built | Why |
|---|---|
| live tick capture | history is the chosen source |
| sending our own history requests | scrolling already gets the data |
| scheduling / unattended runs | on-demand only |
| volume features | the broker sends `volume: 0` on every frame |
| POC from ticks | no ticks in history; POC must come from bar geometry |

---

## trade

Places Blitz orders on a named account through the same extension bridge. The account is a positional argument on every subcommand (`balance`, `positions`, `quote`, `buy`, `watch`, `inspect`).

```powershell
# account state
.\.venv\Scripts\python.exe -m tools trade balance demo
.\.venv\Scripts\python.exe -m tools trade positions live1
.\.venv\Scripts\python.exe -m tools trade quote demo --asset US2000_N

# print the exact frame, send nothing
.\.venv\Scripts\python.exe -m tools trade buy demo --asset US2000_N --direction call --dry-run

# one order, $1, wait for settlement
.\.venv\Scripts\python.exe -m tools trade buy demo --asset US2000_N --direction call --stake 1 --size 60 --watch

# wait for settlement
.\.venv\Scripts\python.exe -m tools trade watch demo --option-id <id>

# explain a recorded log
.\.venv\Scripts\python.exe -m tools trade inspect demo
```

| Flag | Meaning |
|---|---|
| `--asset` | symbol resolved through `asset_names.json` |
| `--direction` | `call` or `put` |
| `--stake` | default 1.0, capped by `--max-stake` |
| `--size` | expiry in seconds; **minimum 30** (1–29 refused by the broker) |
| `--payout` | payout percent; omit it and the broker is asked for the live quote |
| `--dry-run` | print the frame and send nothing |
| `--watch` | wait for the settlement in the same run |
| `--log-frames` | record every received frame to `data/trade/` |
| `--expired-in` | probe: override the `expired` offset (default `size − 1`) |

`trade inspect` reads both log shapes — `data/capture/*/frames.jsonl` and
`data/trade/frames-*.jsonl` — and pairs each order with its reply and
settlement. `--names` lists frame counts, `--grep TEXT` searches any payload,
`--payout` prints the frames that carry a payout or quote key.

Safety: pinned account balance, one open position per asset, stake cap, intent journaled and fsynced before send, no retry of a buy, stale price refused, global kill switch at `data/trade/KILL` plus optional per-account kill file. Demo accounts derive `demo_only`; live accounts use `demo=false` on their pinned balance.

`history_data harvest <account>`, `trade <account>`, and `runner.py <account>` all use the account's bridge port (`demo` 8767, `live1` 8766) — run one process at a time per port. The extension popup requires an explicit per-profile Bridge port selection.pup sets the port per Chrome profile.

See [IQ Option API](../docs/system/19_IQ_OPTION_API.md) and the [package reference](../iqoption_api/README.md).

---

## eval_trade

Reconstruct and explain one recorded trade or candidate from **asset + time**.
Read-only and offline; it never opens the bridge or calls the broker.

```powershell
# trade at 10:56 local (asset schedule timezone; US 2000 = UTC+03:00)
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56"

# candidate ledger row, traded or rejected
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:52:02" --candidate

# structured or saved report
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --json
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --write
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --compare
```

The card includes the verdict, a **180s tick walk** before the trigger, signal
receipt and chain state, logistic feature attribution from the package models,
execution audit, price reconstruction (MFE/MAE, key ticks), 1m bars and trend
context, same-trigger candidates and counterfactuals, optional historical
analogs, and evidence paths. See [`tools/eval_trade/README.md`](eval_trade/README.md).

---

## martingale

Calculate and configure payout-aware martingale ladders (86% floor default).
Martingale is disabled in settings until explicitly enabled.

```powershell
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1 --max-level 5
.\.venv\Scripts\python.exe -m tools martingale set live1 --stake 1 --enable
.\.venv\Scripts\python.exe -m tools martingale show live1
.\.venv\Scripts\python.exe -m tools martingale reset live1 --asset US2000_N
```

See [`tools/martingale/README.md`](martingale/README.md) for the ladder math,
`--max-level`, cent rounding, and runtime behavior.

---

## signal

Signal dataset/training/evaluation research. It reads `settings.json` (no account, no `--settings` flag); signal sets are inline in schema 5 settings.

```powershell
# event dataset and evaluation
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N
.\.venv\Scripts\python.exe -m tools signal evaluate --package <package> --dataset <dataset> --asset US2000_N --payout 0.86
```

| Flag | Meaning |
|---|---|
| `--asset` | broker asset name, resolved to the history folder |
| `--size` | candle size in seconds (default 60) |
| `--payout` | payout used for break-even and EV (default 0.85) |
| `--limit-segments` | use only the most recent N segments |
| `--json` | print the report as JSON |

Settlement is the `entry + 60s` candle close, a proxy — not a tick observation.
A rule report is a baseline, not evidence of an edge. See
[Signal Engines](../docs/system/21_SIGNAL_ENGINES.md).

---

## report

Render a run from its journals and reconcile it with the broker order journal.

```powershell
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools report --run latest --json
.\.venv\Scripts\python.exe -m tools report --run latest --write
.\.venv\Scripts\python.exe -m tools report --list
```

| Flag | Meaning |
|---|---|
| `--run` | run id, or `latest` (default) |
| `--list` | list runs with mode, trades, win rate, net |
| `--json` | print the report as JSON |
| `--html` | print the static HTML report |
| `--write` | write `report.json`, `report.md`, `report.html` into the run directory |
| `--broker-journal` | override the broker journal recorded in `run.json` (`execution.broker_journal`, per account) |

The report reads `run.json`, `events.jsonl`, `signals.jsonl`, `trades.jsonl`,
and the broker journal recorded in the run (per-account order journal). It never re-simulates a trade and never invents an
outcome. Reconciliation issues are `missing_option_id`, `missing_confirmation`,
`missing_settlement`, `outcome_mismatch`, and `profit_mismatch`.
See [Logging and Reporting](../docs/system/22_LOGGING_AND_REPORTING.md).

---

## manual

Offline walk, replay, decision-journal analytics, and backtesting over the
event-driven candidate ledger, decision journal, and context cards.

```powershell
# inspect / walk / summary
.\.venv\Scripts\python.exe -m tools manual inspect --run latest --candidate 20
.\.venv\Scripts\python.exe -m tools manual walk --run latest --asset US2000_N --from "10:46" --to "11:30" --reveal
.\.venv\Scripts\python.exe -m tools manual summary --run latest

# decision journal summary and manual-vs-model comparison
.\.venv\Scripts\python.exe -m tools manual journal --run latest --format md
.\.venv\Scripts\python.exe -m tools manual compare --run latest --model v4 --threshold 0.5376

# interactive replay (labels hidden until decision) and backtest
.\.venv\Scripts\python.exe -m tools manual replay --run latest --asset US2000_N --write
.\.venv\Scripts\python.exe -m tools manual backtest --run latest --asset US2000_N --stake-mode dynamic

# learning-loop dataset
.\.venv\Scripts\python.exe -m tools manual dataset --run latest --output data\event_datasets\manual\latest.jsonl
```

`--run latest` picks the newest run directory under the candidate ledger. The
tool never opens the bridge or contacts the broker; legacy rows without a
context card are shown with a clear notice. See
[`tools/manual/README.md`](manual/README.md) for reason codes, replay prompt
syntax, and decision-journal paths.

---

## playbook

Build a versioned, static, asset-agnostic event playbook and its initial
manual scorecard from historical tick data. The frozen bundle under
`config/playbooks/{version}/` is never overwritten; caches and review reports
live under `data/playbooks/{version}/`.

```powershell
.\.venv\Scripts\python.exe -m tools playbook inventory
.\.venv\Scripts\python.exe -m tools playbook scan --version v1
.\.venv\Scripts\python.exe -m tools playbook profile --version v1
.\.venv\Scripts\python.exe -m tools playbook walk --version v1
.\.venv\Scripts\python.exe -m tools playbook draft --version v1
.\.venv\Scripts\python.exe -m tools playbook calibrate-scorecard --version v1
.\.venv\Scripts\python.exe -m tools playbook validate --version v1
.\.venv\Scripts\python.exe -m tools playbook freeze --version v1
.\.venv\Scripts\python.exe -m tools playbook verify --version v1
.\.venv\Scripts\python.exe -m tools playbook list
.\.venv\Scripts\python.exe -m tools playbook show --version v1
.\.venv\Scripts\python.exe -m tools playbook match --version v1 --input data\playbooks\v1\discovery\US2000_N.parquet --limit 5
.\.venv\Scripts\python.exe -m tools playbook evaluate-matcher --version v1 --write
```

The playbook covers all ten candidate families (5 events × 2 readings,
including event-2 continuation / edge re-entry bounce). The initial scorecard
has seven axes and a 17-point maximum. The runtime matcher reads the frozen
bundle plus the separate `config/playbooks/matcher-policy.json`; policy tuning
never edits the frozen playbook or scorecard. See
[`tools/playbook/README.md`](playbook/README.md) for artifact layout, gates,
vetoes, matcher policy, sizing bands, and calibration details.

---

## playbook_v3

Build the Signal Engine v6 event-level dataset and outcome-derived v3
playbook/scorecard bundle (broker-primary labels, causal v6 features,
discovery-only calibration, untouched validation, EV bands). The frozen bundle
lives at `config/playbooks/v3/`; reports go to `data/analysis/v6/`.

```powershell
.\.venv\Scripts\python.exe -m tools playbook_v3 dataset
.\.venv\Scripts\python.exe -m tools playbook_v3 build
.\.venv\Scripts\python.exe -m tools playbook_v3 verify
.\.venv\Scripts\python.exe -m tools playbook_v3 explain --event-index 0 --require-evidence

# All live + all synthetic tick replay and stub simulation (all 17 active assets)
.\.venv\Scripts\python.exe -m tools playbook_v3 replay --workers 8
.\.venv\Scripts\python.exe -m tools playbook_v3 simulate
```

The current real-data bundle is `validation_failed` / `production_ready=false`
and admission is fail-closed until forward validation passes. See
[`docs/system/26_V6_V3_PLAYBOOK_SCORECARD_SPEC.md`](../docs/system/26_V6_V3_PLAYBOOK_SCORECARD_SPEC.md)
for the label contract, feature blocks, gates, bundle hashes, and handoff
contracts.

---

## playbook_v4

Price-only, asset-specific v4 playbook/scorecard for fixed 60-second Blitz:
5-second price bars, causal price-only features, exact tick simulation,
discovery-only calibration, and fail-closed EV/evidence admission. The frozen
bundle lives at `config/playbooks/v4/` and covers **all 17 catalog assets**
with **127 setup families** (39 `watch`, 88 `excluded`); reports go to
`data/analysis/v6/`. Every asset has at least one `watch` family for explicit
demo watch trading, and the bundle remains `insufficient_validation` /
`production_ready=false`.

```powershell
# Default build covers every lane in settings.json; --asset/--assets build subsets
.\.venv\Scripts\python.exe -m tools playbook_v4 build
.\.venv\Scripts\python.exe -m tools playbook_v4 build --asset AXY
.\.venv\Scripts\python.exe -m tools playbook_v4 verify
.\.venv\Scripts\python.exe -m tools playbook_v4 explain
.\.venv\Scripts\python.exe -m tools playbook_v4 explain --require-evidence
.\.venv\Scripts\python.exe -m tools playbook_v4 simulate
```

The six base templates (fresh `ret_24`, fast `ret_12`, EMA and RSI overbought
PUT fades; EMA and RSI oversold CALL bounces) are applied to every asset; 25
supplemental price-only families cover the seven assets whose base templates
produced no watch family (selected from a retrospective 580-rule-per-asset
scan, still discovery-fit and demo-watch only). Live support is tiny, bootstrap
CIs cross zero, multiplicity over 9,860 scanned rules is non-significant, and
several payouts are not live-verified.

The local gitignored `settings.test.json` sandbox enables all 17 lanes for the
`demo` account in **demo watch mode** via the `price_v4` engine (fixed $3,
`max_open_trades: 17`, one position per asset; empty `enabled_families` selects
all watch families per asset). The catalog exceeds the 10-lane per-runner limit,
so run the two static lane sets concurrently on the same demo daemon:

```powershell
.\.venv\Scripts\python.exe -m tools bridge start demo --test
.\.venv\Scripts\python.exe runner.py check demo --test --lane-set non_otc
.\.venv\Scripts\python.exe runner.py check demo --test --lane-set otc
.\.venv\Scripts\python.exe runner.py demo --test --lane-set non_otc
.\.venv\Scripts\python.exe runner.py demo --test --lane-set otc
```

Live accounts reject `allow_watch_families`; enable/disable named asset-scoped
families with `enabled_families` / `disabled_families` in the `price_v4` signal
set. v4 is the demo-watch tradeable branch; v3 is the research/testing branch
(iterating as `v3.1`, `v3.2`, ...) and v5 is the planned next playbook +
scorecard candidate. Expanded 2/3/5-minute expiries are tabled and **not**
implemented; all playbook paths remain fixed 60-second Blitz. See
[`docs/system/27_V4_PRICE_PLAYBOOK_SCORECARD_SPEC.md`](../docs/system/27_V4_PRICE_PLAYBOOK_SCORECARD_SPEC.md),
[`docs/planning/playbook-branching-policy.md`](../docs/planning/playbook-branching-policy.md),
and [`docs/planning/v5-playbook-scorecard-context.md`](../docs/planning/v5-playbook-scorecard-context.md).

## signal_v6

Native v6 trained dataset/package workflow on the v4 playbook candidates
(engine `signal_v6`, modes `manual` and `trained`; package schema 9.0.0).

```powershell
.\.venv\Scripts\python.exe -m tools signal_v6 dataset --asset AXY
.\.venv\Scripts\python.exe -m tools signal_v6 train --asset AXY --dataset data\event_datasets\AXY\v6_trained.jsonl --write
.\.venv\Scripts\python.exe -m tools signal_v6 evaluate --asset AXY --dataset data\event_datasets\AXY\v6_trained.jsonl --package data\models\AXY\v6_trained.json
.\.venv\Scripts\python.exe -m tools signal_v6 verify-package --asset AXY --package data\models\AXY\v6_trained.json
```

Packages default to `promotion_scope: paper`; live promotion is refused until
production evidence gates pass. See
[`docs/system/28_SIGNAL_V6_ENGINE_SPEC.md`](../docs/system/28_SIGNAL_V6_ENGINE_SPEC.md).

---

## Adding a tool

1. `tools/<name>/` with `__init__.py`, `cli.py`, `README.md`.
2. Expose `main(argv) -> int`.
3. Register it in `COMMANDS` in `tools/__main__.py`.

---

*Last updated: 2026-12-18*
