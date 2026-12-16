# IQ Option Bot

Status: Current

> **Rebuild in progress.** The previous `engine/` package and `config/default.toml` were removed. This repository trades **IQ Option** and is not Pocket Auto v3 - Pocket Auto v3 is a concept donor only. The runnable paths are account-based paper, demo, and pinned live accounts.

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
> Not a working trading bot. Live trading is an owner-authorized trial: fixed $1 stake by default (optional payout-aware martingale ladder disabled by default) on pinned accounts, no loss cap, kill switch, and per-account day ledgers. There is no demonstrated edge on real data.

## Accounts and Commands

`settings.json` (schema 5) declares five global lanes, named signal sets, and accounts. The account name is the runner command:

```powershell
# normal trading (Blitz orders; no confirmation flag)
.\.venv\Scripts\python.exe runner.py demo
.\.venv\Scripts\python.exe runner.py live1

# local paper settlement using the account's lanes and risk
.\.venv\Scripts\python.exe runner.py demo --paper
.\.venv\Scripts\python.exe runner.py live1 --paper

# signal-only journaling (no orders; tracks hypothetical 60s risk settlements)
.\.venv\Scripts\python.exe runner.py demo --signal-only
.\.venv\Scripts\python.exe runner.py live1 --signal-only

# validate one account; add --test for the local untracked settings.test.json
.\.venv\Scripts\python.exe runner.py check demo
.\.venv\Scripts\python.exe runner.py check live1 --test

# fixture replay (always paper; account supplies lanes/signal set)
.\.venv\Scripts\python.exe runner.py replay demo --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay
```

- `demo`: demo kind, bridge port `8767`, signal set `trained_v4` (paper-scope v4 packages), fixed $1, `max_open_trades=5` (one per asset).
- `live1`: live kind, bridge port `8766`, signal set `trained_v4_live` (live-scope v4 packages for US2000, gold, SPX, oil, DXY), fixed $1, `max_open_trades=5`, no martingale. Gold, SPX, oil, and DXY live manifests were owner-authorized without live-tick validation.
- `--paper` and `--signal-only` are mutually exclusive. `--test` selects the gitignored full-copy `settings.test.json` sandbox on runner commands.
- No `--settings` flag and no live confirmation flag. Bare `runner.py` lists known accounts and exits 2.
- Signal sets: `trained_v4`, `trained_v4_live`, `manual` (`config/manual/`). The active playbook is the **v2 hard cut** (`playbook.version: v2`, production statuses): deterministic integer scorecard points (15 max) -> shared day-blocked-OOF probability lookup table -> per-family integer score offset -> canonical **8-band** table (`below_breakeven`, `edge_low_1..3`, `edge_moderate_1..2`, `edge_high_1..2`; caps 1.0/1.0/1.0/1.0/1.25/1.5/1.75/2.0). `below_breakeven`/unknown deny, the three `edge_low_*` bands are fixed-only, the higher bands allow dynamic stake up to their caps. Manual accounts require `playbook.enabled` with `shadow` or `enforce`; manual probability is the v2 scorecard table lookup. Legacy manual profile files (currently pinned for gold) are untouched and their old four-band tables are ignored until profiles are recreated on v2.
- Playbook `shadow` is order-neutral; only `enforce` uses scorecard ranking/conflict gates.

## Data Collection

History is collected on demand by scrolling the chart:

```powershell
# harvest on the account's bridge port; press Ctrl+C when scrolled far enough
.\.venv\Scripts\python.exe -m tools history_data harvest demo

# check what you have
.\.venv\Scripts\python.exe -m tools history_data status
```

Output lands in `data/history/assets/{asset}/`: `candles-5s.csv` (`broker_seed`) and `derived-ticks.csv` (`candle_derived`).

## Trading Tools

Orders go through the same extension bridge as the data tool. Tools take the account positionally:

```powershell
# balance / positions / quote
.\.venv\Scripts\python.exe -m tools trade balance demo
.\.venv\Scripts\python.exe -m tools trade positions live1
.\.venv\Scripts\python.exe -m tools trade quote demo --asset US2000_N

# print the exact frame, send nothing
.\.venv\Scripts\python.exe -m tools trade buy demo --asset US2000_N --direction call --dry-run

# one order and wait for settlement
.\.venv\Scripts\python.exe -m tools trade buy demo --asset US2000_N --direction call --stake 1 --size 60 --watch

# explain a recorded log
.\.venv\Scripts\python.exe -m tools trade inspect demo
```

Order journals and day ledgers are per account (`data/trade/{account}-orders.jsonl`, `data/trade/{account}-ledger/`); ticks, candidates, and decision journals are shared by asset. Martingale is per account (`tools martingale calc|set|show|reset`); fixed stake is the default.

## Offline Tools (No Account)

```powershell
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N
.\.venv\Scripts\python.exe -m tools playbook verify --version v1
.\.venv\Scripts\python.exe -m tools manual journal --run latest --format md
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56"
```

## Setup

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tools\install_hooks.py
```

The hook installer points `core.hooksPath` at `.githooks/`, so the documentation checker runs before each commit.

Load the extension: open `chrome://extensions`, enable Developer mode, **Load unpacked**, select `chrome-extension/`, set the per-profile bridge port (`8766` live profile, `8767` demo profile), then reload an IQ Option page. The forwarder reconnects every two seconds and queues up to 2000 frames while disconnected. On macOS use separate `--user-data-dir` Chrome instances.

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
  -> ws://127.0.0.1:<account.port>    demo 8767 / live1 8766 per Chrome profile
  -> iqoption_api/transport.py        bridge: envelope, frame memory, sinks,
                                      one client id per tab, active_id -> owner
  -> iqoption_api/ticks.py            per-asset subscription, received_at, stale guard
  -> engines/market/                  normalize to TickData for one lane
  -> engines/signal/                  Data Engine + account signal set engine
  -> engines/risk/                    shared fixed/martingale/dynamic stake engine
  -> engines/execution/               paper settlement or Blitz order, one engine per lane
  -> engines/execution/portfolio.py   shared guard, exposure counts, per-account day ledger
  -> journals + telemetry + run store
```

A command — an order, an account request — is sent back to **one** tab: the one whose chart streams that `active_id`. Broadcasting would inject the same order frame into every open chart.

## Repository Layout

```text
iqoption-bot/
├── runner.py               # <account> | check | asset-discover | replay
├── settings.py             # schema 5 loader: lanes, signal_sets, accounts
├── settings.json           # single tracked document; balance ids pinned
├── settings.test.json      # local gitignored sandbox (--test)
├── config/manual/          # profiles, shared scoring, gate/cooldown overlays
├── config/playbooks/       # active frozen v2 bundle + matcher policy (8 bands); v1 historical
├── iqoption_api/           # Bridge, tick subscriptions, protocol shapes, Blitz orders
├── engines/                # Contracts, data, events, market, signal, risk, execution, storage, telemetry
├── chrome-extension/       # MV3 capture extension (explicit bridge port per Chrome profile)
├── tools/                  # trade, history_data, signal, playbook, manual, martingale, report, eval_trade
├── data/                   # Local artifacts (gitignored)
├── tests/                  # Focused unittest coverage
└── docs/                   # Start at docs/00_ORIENTATION.md
```

## What It Does Not Do Yet

- No complete risk manager beyond fixed stake or optional explicit martingale/dynamic sizing, one position per asset, account max-open, payout floor, kill switch, and per-account day ledgers; the owner disabled daily-loss and session caps.
- Manual mode is hard-gated by the canonical 8-band v2 table (`below_breakeven`/unknown deny, `edge_low_1..3` fixed only, graduated dynamic caps 1.25/1.5/1.75/2.0) and needs the playbook matcher enabled; the committed accounts use trained sets, so selecting manual is a `signal_set` config edit. The checked-in gold manual profile files predate v2 and must be recreated on the v2 scorecard/table before they are used.
- `live1` runs five lanes with five concurrent fixed-$1 positions; four promoted live packages have no live-tick validation and five simultaneous positions have not been observed live.
- Every traded asset needs its own open chart; `-op`/`:N` instruments stream only during exchange hours.
- No evidence of positive expected value after payout. `settings.test.json` is a local sandbox; `--test` on a live account can place real orders.

## Documentation

- [docs/00_ORIENTATION.md](docs/00_ORIENTATION.md) — start here
- [AGENTS.md](AGENTS.md) — source of truth, architecture, commands, decisions
- [RUNBOOK.md](RUNBOOK.md) — operating accounts, paper, demo, live, manual mode
- [docs/index.md](docs/index.md) — full index
- [docs/system/03_CONFIGURATION.md](docs/system/03_CONFIGURATION.md) — schema 5 reference
- [docs/planning/active-build-plan.md](docs/planning/active-build-plan.md) — active milestones
- [docs/system/10_LIMITATIONS_AND_BACKLOG.md](docs/system/10_LIMITATIONS_AND_BACKLOG.md) — what to improve next

## Safety

- Research project, not financial advice.
- Automated trading may violate IQ Option's terms or local regulations. Verify before any live use.
- Normal live account commands send orders without a confirmation flag; live accounts pin their balance id, kill switch (global and optional per-account) must be absent, and packages must have `promotion_scope: live`.
- Live has no daily-loss cap; the persistent per-account ledger at `data/trade/{account}-ledger/` is the daily record.
- The validation gate in [Model Validation](docs/system/09_MODEL_VALIDATION.md) is **not met**; live is an explicit owner override.
- Never commit credentials, tokens, or SSIDs. Pinned balance ids are intentionally committed in `settings.json` by owner decision; `settings.test.json` is gitignored.

## Requirements

- Windows with PowerShell, Python 3.11 or newer, Chrome or a Chromium-based browser.
- `websockets`, `numpy`, `pandas`, `pyarrow`, `scikit-learn`, `lightgbm`, and `shap` per `requirements.txt`.

---

*Last updated: 2026-12-16*
