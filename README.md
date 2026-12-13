# IQ Option Bot

Status: Current

> **Rebuild in progress.** The previous `engine/` package and `config/default.toml` were removed. This repository trades **IQ Option** and is not Pocket Auto v3 — Pocket Auto v3 is a concept donor only. The runnable path is paper-only.

## What This Is

Four layers:

| Layer | What it does | Owner |
|---|---|---|
| **Tick ingress** | Chrome extension → `components/receiver.py` → `runner.py` | unique to this repository |
| **Data Engine** | Ticks → candles, tick profiles, market snapshot | concept borrowed, code vendored in `pocket_core/` |
| **Signal Engine** | Snapshot → candidate events | concept borrowed, code vendored in `pocket_core/` |
| **Execution Engine** | Paper settlement today; Blitz broker orders are a later target | unique to this repository |

IQ trains **its own models on its own data**. No Pocket-trained artifact is imported.

> [!WARNING]
> Not a working trading bot. There is no broker execution, no complete risk manager, no kill switch, and no demonstrated edge on real data.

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

## Paper Lane (On Hold)

```powershell
# Validate settings, calibration, and the event package
.\.venv\Scripts\python.exe runner.py check

# Deterministic replay, no browser
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\btcusd_ticks.jsonl --data-root .tmp\paper-replay

# Live paper lane (extension + receiver)
.\.venv\Scripts\python.exe runner.py paper
```

Paper mode uses one open trade, a fixed stake, local-tick settlement, and no martingale. It never places a broker order. See [Paper Runtime and Engines](docs/system/18_PAPER_RUNTIME_AND_ENGINES.md).

## Setup

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tools\install_hooks.py
```

The hook installer points `core.hooksPath` at `.githooks/`, so the documentation checker runs before each commit.

Load the extension: open `chrome://extensions`, enable Developer mode, **Load unpacked**, select `chrome-extension/`, then reload an IQ Option page. The forwarder reconnects every two seconds and queues up to 500 messages while disconnected.

## Verify Ticks

Watch the receiver console:

```text
asset=... active_id=... close=... open=... min=... max=... volume=... at=...
```

If the prices match the platform, capture is working. `volume` is not verified traded volume, and `at` is never promoted to an event timestamp — `received_at` is.

## Architecture

```text
IQ Option Traderoom
  -> chrome-extension/inject.js       observe page WebSocket (MAIN world)
  -> chrome-extension/content.js      validated forwarder, reconnect + queue
  -> components/receiver.py           validate, stamp received_at, buffer, sink
  -> engines/market/     normalize to TickData, filter active_id
  -> engines/signal/     pocket_core Data Engine + TriggerEngine
  -> engines/execution/  paper settlement
  -> journals + telemetry + run store
```

Planned:

```text
chart history  -> history_data harvest -> candles + derived ticks -> IQ-owned models
signal         -> (future) broker order  -> Blitz (demo first)
```

## Repository Layout

```text
iqoption-bot/
├── runner.py               # paper | check | asset-discover | replay
├── settings.json           # Asset, signal, receiver, execution, storage
├── config/                 # Event calibration overlay
├── pocket_core/            # Vendored Data + Signal engine (generated; do not edit)
├── engines/                # Market, signal, execution, risk, storage, telemetry
├── components/receiver.py  # Tick-feed boundary
├── chrome-extension/       # MV3 capture extension
├── tools/                  # history_data (harvest, status) + repo maintenance
├── data/                   # Local artifacts (gitignored)
├── tests/                  # Focused unittest coverage
└── docs/                   # Start at docs/00_ORIENTATION.md
```

## What It Does Not Do Yet

- No broker order execution; no demo or live order path.
- No kill switch, and no complete risk manager.
- No IQ-trained model artifact yet.
- No dataset export or training pipeline yet.
- No broker history client yet.
- Single instrument only.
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
- Real-money trading is not supported by the current code.
- Live execution requires the gate in [Model Validation](docs/system/09_MODEL_VALIDATION.md), a risk layer, and a kill switch.
- Never commit credentials, SSIDs, or account data.

## Requirements

- Windows with PowerShell, Python 3.11 or newer, Chrome or a Chromium-based browser.
- `websockets`, `numpy`, `pandas`, `pyarrow`, `scikit-learn`, `lightgbm`, and `shap` per `requirements.txt`.

---

*Last updated: 2026-12-12*
