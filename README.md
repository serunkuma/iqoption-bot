# IQ Option Bot

Status: Current

> **Rebuild in progress.** The previous `engine/` package and `config/default.toml` were removed. This repository trades **IQ Option** and is not Pocket Auto v3 - Pocket Auto v3 is a concept donor only. The runnable paths are paper, demo, and a pinned real account.

## What This Is

Four layers:

| Layer | What it does | Owner |
|---|---|---|
| **Tick ingress** | Chrome extension → `iqoption_api/transport.py` → per-asset tick subscriptions | unique to this repository |
| **Data Engine** | Ticks → candles, tick profiles, market snapshot | concept borrowed, absorbed into `engines/` |
| **Signal Engine** | Snapshot → candidate events | concept borrowed, absorbed into `engines/` |
| **Execution Engine** | Blitz orders through `iqoption_api/`; paper, demo, and live settlement | unique to this repository |

IQ trains **its own models on its own data**. No Pocket-trained artifact is imported.

> [!WARNING]
> Not a working trading bot. The live path is an owner-authorized trial: fixed stake by default (optional payout-aware martingale ladder, disabled by default) on one pinned real account, no loss cap, a kill switch, and a persistent day ledger. There is no demonstrated edge on real data.

## Data Collection (Active)

History is collected on demand by scrolling the chart. No background process.

```powershell
# 1. set the chart timeframe, then run this and scroll left
.\.venv\Scripts\python.exe -m tools history_data harvest

# 2. press Ctrl+C when you have gone far enough — it parses and stores everything

# 3. check what you have
.\.venv\Scripts\python.exe -m tools history_data status
```

Output lands in `data/history/assets/{asset}/`:

```text
candles-5s.csv          broker_seed      OHLC as the broker reported it
derived-ticks.csv       candle_derived   4 points per bar (ohlc4-v1)
```

See [Dataset Store](docs/data/11_DATASET_STORE.md) and [Tools](tools/README.md).

## Trading (Demo)

Orders go through the same extension bridge as the data tool. Everything is demo-only, $1 by default, and Blitz-only.

```powershell
# what the account looks like
.\.venv\Scripts\python.exe -m tools trade balance
.\.venv\Scripts\python.exe -m tools trade positions

# print the exact frame, send nothing
.\.venv\Scripts\python.exe -m tools trade buy --asset BCHUSD_otc --direction call --dry-run

# one 30-second Blitz order at $1, then wait for the settlement
.\.venv\Scripts\python.exe -m tools trade buy --asset BCHUSD_otc --direction call --stake 1 --size 30 --watch

# explain what a recorded log contains
.\.venv\Scripts\python.exe -m tools trade inspect
```

Verified on demo: 30- and 60-second calls and puts, confirmed and settled. The payout is quoted from the broker's own commission table, so `--payout` is optional. The order frame, the reply, and the settlement events are all captured traffic, not invented payloads.

See [IQ Option API](docs/system/19_IQ_OPTION_API.md).

## Execution Lane

`settings.mode` selects the adapter: `paper` simulates locally; `demo` places
Blitz orders on the demo balance and settles from the broker.

```powershell
# Validate settings, calibration, executor, and package
.\.venv\Scripts\python.exe runner.py check

# Deterministic replay, no browser (always paper)
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay

# Live lane; mode=paper or mode=demo in settings.json
.\.venv\Scripts\python.exe runner.py paper

# Bars-only cycle rule report (no browser, no artifact)
.\.venv\Scripts\python.exe -m tools signal report --asset BCHUSD-OTC --payout 0.86

# Run report and broker reconciliation
.\.venv\Scripts\python.exe -m tools report --run latest

# Reconstruct and explain one recorded trade or candidate
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56"

# Optional martingale ladder calculator / settings tool (86% payout floor)
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1
```

Both modes use one position per asset and a fixed stake by default; an optional
payout-aware martingale ladder (`execution.martingale`, disabled by default) can be
calculated and configured with `tools martingale`. Demo and live add a live payout
floor, a kill switch, adopt-on-start, and broker settlement.
Each lane runs its own signal engine; a rule or manual lane needs no artifact, and a
trained lane fails closed without one. See
[Execution and Resolution](docs/system/14_EXECUTION_AND_RESOLUTION.md),
[Paper Runtime and Engines](docs/system/18_PAPER_RUNTIME_AND_ENGINES.md),
[Logging and Reporting](docs/system/22_LOGGING_AND_REPORTING.md), and
[Signal Engines](docs/system/21_SIGNAL_ENGINES.md).

## Setup

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tools\install_hooks.py
```

The hook installer points `core.hooksPath` at `.githooks/`, so the documentation checker runs before each commit.

Load the extension: open `chrome://extensions`, enable Developer mode, **Load unpacked**, select `chrome-extension/`, then reload an IQ Option page. The forwarder reconnects every two seconds and queues up to 2000 frames while disconnected.

## Verify Ticks

Watch the bridge console / tick subscription:

```text
asset=... active_id=... close=... open=... min=... max=... volume=... at=...
```

If the prices match the platform, capture is working. `volume` is not verified traded volume, and `at` is never promoted to an event timestamp — `received_at` is.

## Architecture

```text
IQ Option Traderoom (one tab per traded asset)
  -> chrome-extension/inject.js       observe page WebSocket (MAIN world)
  -> chrome-extension/content.js      validated forwarder, reconnect + queue
  -> ws://127.0.0.1:<bridge.port>     default 8766; set per Chrome profile
  -> iqoption_api/transport.py        bridge: envelope, frame memory, sinks,
                                      one client id per tab, active_id -> owner
  -> iqoption_api/ticks.py            per-asset subscription, received_at, stale guard
  -> engines/market/                  normalize to TickData for one lane
  -> engines/signal/                  Data Engine + that lane's signal engine
  -> engines/execution/               paper settlement or Blitz order, one engine per lane
  -> engines/execution/portfolio.py   shared guard, exposure counts, day ledger
  -> journals + telemetry + run store
```

A command — an order, an account request — is sent back to **one** tab: the one whose
chart streams that `active_id`. Broadcasting would inject the same order frame into
every open chart.

Planned:

```text
chart history  -> history_data harvest -> candles + derived ticks -> IQ-owned models
signal         -> broker order (demo)   -> Blitz, verified end to end
```

## Repository Layout

```text
iqoption-bot/
├── runner.py               # paper | check | asset-discover | replay
├── settings.json           # assets (one lane each), bridge, execution, storage
├── config/                 # Signal calibration overlays (US2000 trained, manual lanes)
├── iqoption_api/           # Bridge, tick subscriptions, protocol shapes, Blitz orders
├── engines/                # Contracts, data, events, market, signal, execution, risk, storage, telemetry
├── chrome-extension/       # MV3 capture extension (explicit bridge port per Chrome profile)
├── tools/                  # history_data, trade, repo maintenance
├── data/                   # Local artifacts (gitignored)
├── tests/                  # Focused unittest coverage
└── docs/                   # Start at docs/00_ORIENTATION.md
```

## What It Does Not Do Yet

- No complete risk manager beyond fixed stake or an optional explicit martingale ladder, one position per asset, payout floor, a kill switch, and a day ledger; the owner disabled daily-loss and session caps.
- No second real account, no fallback: live is pinned to `execution.live_balance_id`.
- Every traded asset needs its own open chart, and only `-op`/`:N` instruments are streamed during exchange hours.
- No evidence of positive expected value after payout.

## Documentation

- [docs/00_ORIENTATION.md](docs/00_ORIENTATION.md) — start here
- [AGENTS.md](AGENTS.md) — source of truth, architecture, commands, decisions
- [RUNBOOK.md](RUNBOOK.md) — operating the paper lane
- [docs/index.md](docs/index.md) — full index
- [docs/planning/active-build-plan.md](docs/planning/active-build-plan.md) — active milestones
- [docs/system/10_LIMITATIONS_AND_BACKLOG.md](docs/system/10_LIMITATIONS_AND_BACKLOG.md) — what to improve next

## Safety

- Research project, not financial advice.
- Automated trading may violate IQ Option's terms or local regulations. Verify before any live use.
- The live lane requires `--i-understand-live`, an absent kill switch, a pinned real balance, and a `promotion_scope: live` package.
- Live has no daily-loss cap; the persistent ledger at `data/trade/live-ledger/` is the daily record.
- The validation gate in [Model Validation](docs/system/09_MODEL_VALIDATION.md) is **not met**; live is an explicit owner override.
- Never commit credentials, SSIDs, or account data.

## Requirements

- Windows with PowerShell, Python 3.11 or newer, Chrome or a Chromium-based browser.
- `websockets`, `numpy`, `pandas`, `pyarrow`, `scikit-learn`, `lightgbm`, and `shap` per `requirements.txt`.

---

*Last updated: 2026-12-14*
