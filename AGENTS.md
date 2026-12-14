# IQ Option Bot — Agent Guide

Status: Current

> **This file is the single source of truth for any AI agent or developer working in this repository.** Read it fully before making changes. Keep it current when architecture, commands, or decisions change.

---

## Rebuild Status

This repository trades **IQ Option**, not Pocket Option. The previous root `runner.py` and the singular `engine/` package have been intentionally removed from the working tree. Do not restore them or rely on their old commands, `config/default.toml`, `core16-v2`, or `amt-v4`.

The current runnable path is **paper or demo**, selected by `settings.mode`:

- Ticks arrive from IQ Option through the Chrome extension and `iqoption_api/ticks.py`, which turns the bridge's frame stream into per-asset subscriptions.
- `runner.py paper` consumes a subscription, runs the selected signal engine in `engines/`, and either settles locally (`paper`) or places and settles a Blitz order on the demo account (`demo`).
- `runner.py` exposes `paper`, `check`, `asset-discover`, and `replay`.

The active build target is the **US 2000 event lane**: 5s bars for training, ticks for live, a trained package, and a real-money path pinned to one account.

### IQ Option Bot is not Pocket Auto v3

Pocket Auto v3 is a separate project for a different broker. It solved feature construction, signal generation, and model training. This repository **borrows those concepts**; it does not import Pocket's runner, does not install Pocket at runtime, and does not transfer Pocket-trained artifacts.

The donor's Data Engine and signal engines were absorbed once into `engines/` at a pinned commit and are now ordinary IQ-owned code; the absorption is recorded in `docs/reference/DONOR_ABSORPTION.md`. There is no sync contract and no runtime import of the donor.

Two things are unique to IQ Option Bot:

1. **Tick ingress** — the bridge and tick-subscription boundary feeding tick-by-tick data.
2. **The execution engine** — Blitz orders, positions, and broker settlement through the IQ Option API.

IQ trains its own models on its own data and owns its own dataset and artifacts.

---

## 1. Canonical Vocabulary

Use these terms exactly. Do not invent synonyms in individual documents.

| Term | Means exactly | Never means |
|---|---|---|
| **Tick ingress** | Chrome extension → `iqoption_api/transport.py` (bridge) → `iqoption_api/ticks.py` (per-asset subscription) → `runner.py`. Unique to this repository. | a Pocket Auto feature |
| **Data Engine** | Ticks → candles, tick profiles, market snapshot. Concept borrowed; absorbed into `engines/data/`. | "Pocket Auto 3" |
| **Signal Engine** | Context → candidate events and signals. Concept borrowed; absorbed into `engines/signal/`. | the whole bot |
| **Execution Engine** | Blitz order placement, position tracking, settlement. Unique to this repository. | paper bookkeeping only |
| **IQ Option API** | The private in-repo package `iqoption_api/`: the extension bridge, tick subscriptions, and Blitz order placement. | the donor project |
| **Bridge** | The one local socket on `ws://127.0.0.1:8766` that receives every broker frame and can send frames back. | a second session |
| **Tick subscription** | A filter and queue over that one stream for one `active_id`. Does not ask the broker for anything. | a broker subscribe request |
| **Absorbed engine** | Donor code copied once into `engines/`; now IQ-owned and editable. | an installed dependency |
| **Concept donor** | Pocket Auto v3: a design source we borrow from. | an upstream of this repository |
| **Candidate event** | One evaluated setup the Signal Engine proposed. | a placed trade |
| **Blitz round** | A rolling binary contract that expires `created + expiration_size` seconds after the broker accepts it. | a wall-clock minute boundary |
| **Paper trade** | A locally recorded trade with local-tick settlement. No broker order. | a demo or live order |

---

## 2. What This System Does

Four layers, in order:

1. **Tick ingress** — a Chrome extension forwards IQ Option WebSocket frames to one bridge, which validates the envelope, stamps `received_at`, and fans ticks out to per-asset subscriptions. Unique to this repository.
2. **Data Engine** — `engines/data/` turns ticks into clock-aligned candles, tick profiles, and a market snapshot. Concept borrowed from the donor project.
3. **Signal Engine** — `engines/signal/` evaluates the snapshot and proposes candidate events. Concept borrowed from the donor project.
4. **Execution Engine** — `iqoption_api/` places demo Blitz orders through the extension bridge; `engines/execution/` selects paper or demo settlement.

**Implemented but unproven:** a real-money Blitz path on a pinned account with a fixed stake, one open trade, a payout floor, a kill switch, and a persistent day ledger. **Not implemented:** a complete risk manager (the owner disabled the loss cap), multi-instrument rotation, and any demonstrated edge on real data. Never describe this as a working trading bot.

Trading is **Blitz only**: a rolling contract that expires `created + expiration_size` seconds after the broker accepts it. Start on the demo account.

---

## 3. Repository Layout

```text
iqoption-bot/
├── runner.py                       # paper | check | asset-discover | replay
├── settings.py                     # Typed settings loader
├── settings.json                   # Asset, signal, bridge, execution, storage, telemetry
├── asset_names.json                # Generated asset registry: active_id -> name + metadata
├── config/
│   ├── cycle_driven.bch.rule.json      # Cycle rule lane (kept as dead code)
│   └── event_driven.us2000.trained.json # Event trained lane (US2000 5s package)
├── iqoption_api/                   # Bridge, tick subscriptions, protocol shapes, Blitz orders
│   ├── transport.py                # ws 8766 bridge, shared with the history tool
│   ├── ticks.py                    # per-asset tick subscriptions over that one stream
│   ├── protocol.py                 # frame builders and parsers
│   ├── client.py                   # IQClient facade
│   ├── inspect.py                  # read a frame log: orders, replies, settlements
│   └── README.md                   # package reference: every verified frame shape
├── engines/
│   ├── contracts.py                # TickData, Candle, Signal, RuntimeState
│   ├── data/                       # Data Engine
│   ├── events/                     # Event primitives
│   ├── market/                     # Asset registry, subscription -> TickData feed
│   ├── signal/                     # Calibration, package preflight, runtime, lanes
│   ├── execution/                  # Execution protocol, paper engine, settlement
│   ├── risk/                       # Fixed stake
│   ├── runtime/                    # RunSession identity/journals/report, provenance
│   ├── storage/                    # Runs, journals, candidates, tick store, dataset writer
│   └── telemetry/                  # Heartbeat and event lines
├── tools/                          # CLI hub: python -m tools <command>
│   ├── __main__.py
│   ├── history_data/               # Data acquisition: harvest | status
│   ├── signal/                     # report | dataset | train | evaluate | inspect
│   ├── trade/                      # Demo Blitz orders: balance | positions | buy | watch | inspect
│   ├── check_docs.py
│   ├── install_hooks.py
│   └── discover_asset.py
├── chrome-extension/               # MV3 extension: inject.js (MAIN world), content.js (forwarder)
├── data/                           # Local artifacts (gitignored)
├── tests/                          # Focused unittest coverage
└── docs/                           # Documentation tree (start at docs/00_ORIENTATION.md)
```

`data/` is local and gitignored.

`engines/` and `settings.py` live at the repository root. The absorbed donor code was rewritten into `engines/`, so nothing imports a `core` or `pocket_core` package.

---

## 4. How to Run

### Prerequisites

- Windows with PowerShell, Python 3.11 or newer, Chrome or a Chromium-based browser.
- An IQ Option account with access to the Traderoom.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tools\install_hooks.py
```

`install_hooks.py` points `core.hooksPath` at `.githooks/` so the documentation checker runs before each commit. Check with `--status`; remove with `git config --local --unset core.hooksPath`.

### Data collection (active)

History is collected on demand: open the chart, scroll, run one command, press Ctrl+C.

```powershell
# scroll the chart; Ctrl+C parses and stores everything
.\.venv\Scripts\python.exe -m tools history_data harvest

# what is stored
.\.venv\Scripts\python.exe -m tools history_data status
```

Output lands in `data/history/assets/{asset}/` as `candles-{size}s.csv` (`broker_seed`) and `derived-ticks.csv` (`candle_derived`).

The history tool, the trade tool, and the paper lane all bind the single bridge on port `8766`, so run one at a time.

### Trading (demo only)

Orders go through the same extension bridge as the data tool:

```powershell
# what the account looks like
.\.venv\Scripts\python.exe -m tools trade balance
.\.venv\Scripts\python.exe -m tools trade positions

# print the exact frame, send nothing
.\.venv\Scripts\python.exe -m tools trade buy --asset BCHUSD_otc --direction call --dry-run

# one demo order at $1, 30-second Blitz, wait for the settlement
.\.venv\Scripts\python.exe -m tools trade buy --asset BCHUSD_otc --direction call --stake 1 --size 30 --watch

# settle an order placed earlier
.\.venv\Scripts\python.exe -m tools trade watch --option-id <id>

# explain a recorded log: orders, replies, settlements
.\.venv\Scripts\python.exe -m tools trade inspect
.\.venv\Scripts\python.exe -m tools trade inspect --names
.\.venv\Scripts\python.exe -m tools trade inspect --payout
```

`trade inspect` reads both log shapes (`data/capture/*/frames.jsonl` and `data/trade/frames-*.jsonl`) and pairs each order with the reply that shares its `request_id` and the settlement that names its `option_id`.

Safety: demo balance only (type 4), one open position, stake cap, intent journaled and fsynced before send, no retry of a buy, stale price refused, kill switch at `data/trade/KILL`.

`--dry-run` prints the exact frame and sends nothing. `--log-frames` writes every received frame to `data/trade/frames-<ts>.jsonl` for evidence.

Verified on demo: 60-second call (`14538502354`) and put (`14538504929`), both $1 at payout 85, both confirmed and settled.

A trade run and the paper lane both want the bridge, so a live order and a live paper session cannot overlap.

### Execution lanes (paper or demo)

```powershell
# Discover the IQ active_id; do not run alongside any other bridge user
.\.venv\Scripts\python.exe runner.py asset-discover

# Validate settings, calibration, executor, and the selected engine
.\.venv\Scripts\python.exe runner.py check

# Deterministic fixture replay, no browser (always paper)
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay

# Lane; settings.mode = paper | demo | live (live needs the flag)
.\.venv\Scripts\python.exe runner.py paper

# Real-money start (account and stake come from settings.execution)
.\.venv\Scripts\python.exe runner.py paper --settings settings.live.json --i-understand-live

# Confirm the real account and the live quote before starting
.\.venv\Scripts\python.exe -m tools trade balance --settings settings.live.json
.\.venv\Scripts\python.exe -m tools trade quote --asset US2000_N --settings settings.live.json

# Bars-only cycle rule report (no browser, no artifact)
.\.venv\Scripts\python.exe -m tools signal report --asset BCHUSD-OTC --payout 0.86

# Cycle dataset and package from the broker candle corpus
.\.venv\Scripts\python.exe -m tools signal dataset --engine cycle_driven --asset BCHUSD-OTC --payout 0.86
.\.venv\Scripts\python.exe -m tools signal train --engine cycle_driven --asset BCHUSD-OTC --dataset data\event_datasets\BCHUSD_OTC\cycle_bar.jsonl --output data\models\cycle --version v1
.\.venv\Scripts\python.exe -m tools signal inspect --package data\models\cycle\BCHUSD_OTC\v1

# Event dataset from the stored 5s bars, then train, score, and inspect
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N
.\.venv\Scripts\python.exe -m tools signal train --engine event_driven --asset US2000_N --dataset data\event_datasets\US2000_N\event.jsonl --output data\models\event_us2000 --version v1
.\.venv\Scripts\python.exe -m tools signal evaluate --package data\models\event_us2000\US2000_N\v1 --dataset data\event_datasets\US2000_N\event.jsonl --asset US2000_N --payout 0.86

# Same route from a live tick file (the store every paper run appends)
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N --ticks data\ticks\US2000_N\2026-12-14.csv

# Run report and broker reconciliation
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools report --run latest --write
```

`mode: demo` sends Blitz demo orders; the banner and `run.json` say so. `replay` forces paper. Ctrl+C during an open demo trade waits for the broker settlement, bounded by the contract plus `execution.shutdown_settle_seconds`.

Training defaults to a payout of 0.86. The break-even win rate is `1 / (1 + 0.86) = 53.76%`; a package below that gate on held-out sessions is not an edge. `signal evaluate` scores a frozen package on a dataset — it is not a live result.

US2000 is served on a **5s ohlc4 observation grid**: each broker 5s bar becomes four observations at 0/25/50/75% of the bar. The package manifest pins `observation_grid: ohlc4-5s-v1`, and the live lane aggregates raw ticks into clock-aligned 5s bars before the signal engine sees them. Ticks remain the live source and the tick store still records every raw tick.

Every live paper or demo run appends normalized ticks to `data/ticks/{asset}/{UTC-day}.csv` (`provenance=live`). That store is the training corpus; derived ticks never enter it. `history_data status` reports its row counts.

### Tests and documentation

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
.\.venv\Scripts\python.exe tools\check_docs.py
```

### Extension

1. Open `chrome://extensions`, enable Developer mode.
2. **Load unpacked**, select `chrome-extension/`.
3. Open or reload an IQ Option page. The forwarder reconnects every two seconds and queues up to 2000 frames while disconnected.

The extension has one endpoint, `ws://localhost:8766`. Deleting the old tick forwarder means an already-loaded copy must be reloaded before the paper lane can see ticks.

---

## 5. Architecture

```text
IQ Option Traderoom
  -> chrome-extension/inject.js      (MAIN world; observes the page WebSocket)
  -> window.postMessage              (source = IQ_CAPTURE, direction = in | out)
  -> chrome-extension/content.js     (validated forwarder, reconnect + queue)
  -> ws://localhost:8766             (the only endpoint)
  -> iqoption_api/transport.py       (bridge: envelope, frame memory, sinks, send)
  -> iqoption_api/ticks.py           (per-asset subscription: received_at, stale guard)
  -> engines/market/                 (normalize to TickData for the configured asset)
  -> engines/signal/                 (Data Engine + the selected signal engine)
  -> engines/execution/              (paper settlement or demo Blitz)
  -> engines/storage/ticks.py        (data/ticks: canonical live tick corpus)
  -> engines/runtime/session.py      (RunSession: identity, journals, report)
```

Planned additions:

```text
chart history -> tools history_data harvest -> candles + derived ticks -> IQ-owned models
live ticks    -> tools signal dataset|train|evaluate -> data/models (paper scope)
signal        -> (future) broker order -> live Blitz (demo proven first)
```

`engines/` is a root package; nothing imports a `pocket_core` or `core` package. `engines/runtime/session.py` owns run bookkeeping, so paper, demo, and replay share one payload and one report path.

---

## 6. Configuration

`settings.json` is a single typed document validated by `settings.py`. Unknown keys, wrong types, and unsafe modes raise `SettingsError`.

| Section | Key | Meaning |
|---------|-----|---------|
| — | `schema_version` | Settings schema version; currently `3` |
| — | `mode` | `paper` (local settlement), `demo` (Blitz demo orders), or `live` (real orders on the pinned account) |
| `asset` | `active_id` | Optional override; resolved from the asset registry when null |
| `asset` | `symbol` | **Primary identity**, e.g. `US2000_N` (broker name `US2000:N`) |
| `asset` | `display_name` | Human-readable label |
| `signal` | `engine` | `cycle_driven` or `event_driven`; exactly one runs |
| `signal` | `calibration_path` | That engine's calibration overlay |
| `bridge` | `host`, `port` | Extension bridge bind address and port (default `127.0.0.1:8766`) |
| `execution` | `stake` | Fixed stake; no martingale |
| `execution` | `payout` | Paper only; required for paper settlement |
| `execution` | `min_payout` | Demo percent floor; the live quote must meet it |
| `execution` | `max_open_trades` | One open trade |
| `execution` | `settlement_grace_seconds` | Lateness allowed before `late_estimate` |
| `execution` | `cooldown_seconds` | Pause after a resolved trade |
| `execution` | `settlement_timeout_seconds`, `shutdown_settle_seconds` | Broker settlement waits |
| `execution` | `demo_only`, `kill_switch_path`, `payout_refresh_seconds` | Demo safety and quote refresh |
| `execution` | `live_balance_id`, `live_journal_path`, `live_ledger_root` | Real path: pinned account id, order journal, and the persistent UTC-day ledger |
| `reporting` | `enabled`, `markdown`, `html` | Run report outputs |
| `storage` | `data_root`, `run_root`, `ledger_root`, `model_root`, `manifest_root`, `history_root`, `datasets_root`, `tick_root`, `payout_root` | Local artifact roots |
| `telemetry` | `heartbeat_seconds` | Heartbeat interval |

Bridge host and port may be overridden per run; the staleness window (`STALE_AFTER_SECONDS = 5`) and queue depth (`DEFAULT_QUEUE = 4096`) are fixed in `iqoption_api/ticks.py` and deliberately not configurable.

The symbol is the identity; `active_id` is a wire detail. The registry at `asset_names.json` is resolved from the captured instrument catalogue during `history_data harvest`, and `AssetRegistry` resolves id ↔ name at runtime. A frame whose id does not resolve to the configured symbol is rejected, never silently attributed to it.

---

## 7. Domain Concepts

| Concept | Definition |
|---------|------------|
| Tick event | One accepted live price update forwarded by the extension; not an exchange trade print |
| Tick subscription | A filter and bounded queue for one `active_id` over the shared bridge stream |
| `active_id` | Primary instrument key in the tick payload |
| Whole-minute bucket | Clock-aligned 60-second interval built from ticks |
| Forming bar | The current, incomplete minute; never enters a profile |
| TPO | Time-Price Opportunity: tick count per price bin, a volume proxy |
| POC / VAH / VAL | Highest-tick price bin / value-area edges containing about 70% of ticks |
| Candidate event | One setup the Signal Engine evaluated |
| Blitz round | Rolling contract; the broker sets `exp = created + expiration_size` (30 s and 60 s verified) |
| Payout | Broker profit rate on a winning binary option |
| Breakeven win rate | `1 / (1 + payout)` |
| Paper trade | Locally settled trade; no broker order |
| Demo trade | One Blitz order on the demo balance, confirmed and settled by the broker |
| Provenance | Whether a row came from live ticks or from broker history (`broker_seed`) |

Payload `volume` is not verified traded volume. The broker `at` field is never promoted to an event timestamp; `received_at` is.

---

## 8. Known Decisions and Rationale

| Date | Decision | Rationale |
|------|----------|-----------|
| 2026-11-18 | Treat each accepted frame as a tick/price update | The frame is a live price update; exact candle semantics are unverified |
| 2026-11-18 | Do not trust the payload `volume` field | Not verified as traded volume; tick density is the TPO proxy |
| 2026-11-18 | Build 1-minute candles clock-aligned in absolute time | Avoids broker candle events and DST ambiguity |
| 2026-11-18 | Treat AMT on OTC as a hypothesis with a validation gate | OTC pricing may be synthetic and lacks real auction participants |
| 2026-11-18 | Payout-aware evaluation is mandatory | Accuracy below the payout breakeven loses money |
| 2026-11-21 | Preserve repeated accepted events with distinct sequence identities | Maintain the capture record and make tick-density impact measurable |
| 2026-12-12 | Vendor the event-lane parts into `pocket_core/` through `tools/sync_pocket.py` | Two independent repos; a pinned allowlist makes the snapshot reviewable (superseded 2026-12-14: absorbed once into `engines/`) |
| 2026-12-12 | Run the paper lane with the event trigger directly, fixed stake, one open trade, local-tick settlement | Keeps data/signal logic separate while IQ owns execution and settlement |
| 2026-11-20 | Treat Pocket Auto v3 as reference material, not the implementation target | Keep repository facts and project plans distinct |
| 2026-12-12 | IQ Option Bot is not Pocket Auto v3; Pocket Auto v3 is a concept donor | Prevents conflating two projects with different brokers and data |
| 2026-12-12 | IQ trains its own models on its own data; no Pocket artifact transfer | The donor project's data is a different instrument feed; IQ artifacts must match IQ ticks |
| 2026-12-12 | Training corpus is IQ-collected ticks; broker history is context only | Tick-profile features exist only in the tick stream; training on candles would discard them |
| 2026-12-12 | Trade Blitz only, demo first | Fixed one-minute expiry removes horizon selection and bounds the first live experiment |
| 2026-12-12 | History and execution live in a private `iqoption_api/` package | One boundary for broker protocol; the bot keeps risk and selection (superseded 2026-12-13) |
| 2026-12-13 | Collect history by scrolling the chart and harvesting the page's own requests | No protocol guessing, no send path, and the data arrives as the broker serves it |
| 2026-12-13 | Candles are canonical; ticks are derived with `ohlc4-v1` | History has no ticks or volume, so the corpus must be reproducible from bars |
| 2026-12-12 | Asset name is the identity; `active_id` is resolved from a captured catalogue | Ids are re-listed by the broker and unreadable; every other layer already keys on the name |
| 2026-12-12 | Configured asset is Bitcoin Cash OTC: symbol `BCHUSD_otc`, broker name `BCHUSD-OTC`, active_id `2148` | The working asset was mislabelled as BTC; the capture confirmed the id from the live tick stream |
| 2026-12-13 | Blitz expiry is `created + expiration_size`; the `expired` field we send is advisory | Two live orders returned `exp − created = 60` regardless of the `expired` value sent |
| 2026-12-13 | The reference price may come from `candle-generated.close` or `candles-generated.value`; the broker fills at its own price | The tick-stream frame is the only one present most of the time, and the fill always differed from the reference |
| 2026-12-13 | Account state is requested (`internal-billing.get-balances`, `portfolio.get-positions`), not awaited | An idle page never pushes `balance-changed`, so waiting timed out |
| 2026-12-13 | A missed `option` reply triggers a positions query before failing | One live order was reported "unconfirmed" while a position was open; the journal must never hide that |
| 2026-12-13 | A price older than 5 seconds is refused | A closed chart must not supply a reference price for a live order |
| 2026-12-13 | Payout is quoted: `trading-settings.get-trading-group-params` returns `commissions`, and `payout = 100 − commission` | `profit_percent` is mandatory (broker names the field), and the page has no other source; commission 15 is accepted as 85 |
| 2026-12-13 | A rate refusal is retried once at the broker's `actual_commission` | The refusal is explicit and no position opened, so one correction cannot double-open; a timeout still never resends |
| 2026-12-13 | The Blitz expiry floor is 30 seconds | Sizes 1, 5, 15, 20, 25 and 29 were refused with "active is suspended"; 30, 45 and 60 were accepted. A one-second Blitz does not exist |
| 2026-12-14 | Tick subscription lives in `iqoption_api/ticks.py`; `components/` and port 8765 are deleted | The 8766 bridge already received every candle frame, so the receiver was a duplicate server. One socket, one process, many subscriptions |
| 2026-12-14 | `settings.receiver` is renamed `settings.bridge`; schema_version 2 | The section describes the bridge the paper lane now binds, not a component that no longer exists (superseded 2026-12-14: schema 3 adds `mode: demo` and the execution keys) |
| 2026-12-14 | A tick older than 5 seconds is dropped (`STALE_AFTER_SECONDS`), not configurable | The extension replays up to 2000 queued frames on reconnect; old prices must not reach the signal engine, and a tunable staleness window invites tuning until trades appear |
| 2026-12-14 | Subscriptions filter by `active_id`; the feed resolves the symbol through the injected `AssetRegistry` | Keeps `iqoption_api` from reading the repo's catalogue while allowing `client.subscribe("BCHUSD_otc")` |
| 2026-12-14 | The donor Data Engine and both signal engines were absorbed once into `engines/` at `c53f2cb`; `pocket_core/` and the sync tooling are deleted | One owner, one editable tree. The absorption record keeps the origin and hashes reviewable without a live sync contract |
| 2026-12-14 | `signal.engine` selects exactly one engine: `event_driven` or `cycle_driven` | Both are direct-signal engines; running both would double-count paper trades. A switch is reversible; stacking is not supported |
| 2026-12-14 | Rule and manual modes are runnable; trained modes fail closed without a matching package | A paper lane that silently waits for a missing artifact is worse than one that refuses to start. The cycle rule lane is the wiring smoke path |
| 2026-12-14 | The cycle engine adds `trigger_mode: "bar"` for the bars-only corpus | History has no intra-minute ticks, so the measured C8 entry cannot be evaluated on it. Bar entries are labelled `trigger_kind="bar"` and are never compared with C8 results |
| 2026-12-14 | `payout_floor` must not exceed `execution.payout`; the lane refuses at startup | BCH demo payout is 0.85 and the donor default floor was 0.87; without the check every candidate would abstain and look like a quiet market |
| 2026-12-14 | `settings.mode` is `paper` or `demo`; one `runner.py paper` command runs the configured adapter | The user chose one command; the adapter is explicit in the banner, `run.json`, and `check`. `live` is rejected |
| 2026-12-14 | The demo engine adopts an open position and blocks new orders until flat | A crash must not leave an unaccounted live position or let the next run double-open |
| 2026-12-14 | Broker settlement is authoritative; paper local-tick settlement is never used for a demo trade | The broker's `position-changed` carries the result and profit; a local estimate is not truth |
| 2026-12-14 | Ctrl+C waits for the open broker trade, bounded by the contract plus `shutdown_settle_seconds` | The user chose block-until-settled; a bounded wait avoids an indefinite hang and records `unresolved_broker` otherwise |
| 2026-12-14 | The first demo lane has no session or daily-loss cap | Explicit user choice: one open trade, fixed stake, payout floor, and kill switch only |
| 2026-12-14 | Run reports include JSON, Markdown, and static HTML plus broker-journal reconciliation | The user asked for HTML; reconciliation catches a missing confirmation or a profit mismatch |
| 2026-12-14 | The minimum payout is 0.86 everywhere: `execution.payout`, `execution.min_payout`, both calibration floors, and training defaults | The user set the account's minimum. The gate is `1 / (1 + 0.86) = 53.76%`, so 0.85-era numbers are not evidence for this account |
| 2026-12-14 | Chain memory is deleted, not disabled | The user called it a failed experiment. A dormant feature keeps its schema keys, tests, and store alive; deleting it keeps the event engine honest about what it actually uses |
| 2026-12-14 | The candidate ledger is kept | It is an append-only record of what the engine considered; it costs one JSONL line per candidate and is the raw material for the event dataset |
| 2026-12-14 | Every paper and demo run writes normalized ticks to `data/ticks/{asset}/{UTC-day}.csv` with `provenance=live` | The training corpus must be IQ ticks, not candles. Writing during every run removes a separate capture step and keeps derived ticks out of the corpus |
| 2026-12-14 | A trained package is resolved through a manifest in `data/models/{asset}/{version}.json` with `promotion_scope: paper` | The trainer emits `metadata.json`; the lane needs a reviewable pin naming asset, artifact, scope, and payout. A mismatch fails closed before the bridge opens |
| 2026-12-14 | `RunSession` owns run identity, journals, payload, and report finalisation | Paper, demo, and replay had three copies of the same bookkeeping; one owner means one `run.json` shape and one place a field is added |
| 2026-12-14 | `tests/test_architecture.py` enforces package import boundaries | A layering rule that is only documented decays; the test reads source, so a forbidden import fails even if never executed |
| 2026-12-14 | The active asset is US 2000 (`US2000_N`, broker `US2000:N`, active_id `1473`) | The user chose the index; its 5s history is the only continuous week-long corpus available. The OTC variant was rejected because there is no stored history for it |
| 2026-12-14 | Training and backtesting run on a 5s ohlc4 grid; live ticks are aggregated to the same grid | History has no ticks, but a model trained on 5s bars and served on raw ticks would see different microstructure features. One observation unit keeps train and serve aligned; the tick subscription remains the live source |
| 2026-12-14 | US2000 event lane runs `mode: trained` only; no manual config | The user's target is a trained event model. Manual weights were only a wiring check and are now dead code |
| 2026-12-14 | v0 event package: trained on Dec 7-10 5s data, holdout Dec 11 = 53.87% at 0.86 (EV +0.002, AUC 0.53, 323 trades) | It technically clears the 53.76% gate but the margin is inside noise and the internal folds are weaker (48-54%). It is not evidence of an edge; paper live is the honest test |
| 2026-12-14 | Real money is enabled on one pinned real account whose id lives only in the gitignored `settings.live.json`; $10 fixed stake, `promotion_scope: live` package | Explicit owner decision. The pinned id is mandatory because two real balances are visible and the first non-demo is not stable. Every real order now names the account |
| 2026-12-14 | Live has **no loss cap**; a persistent UTC-day ledger records trades and PnL | Owner decision. The ledger survives restarts so the daily record cannot be erased, and a cap can be added later without changing the settlement path |
| 2026-12-14 | Live requires `--i-understand-live`, an absent kill switch, a real balance holding at least one stake, and scope `live` in the manifest | Startup must be impossible to do by accident or with the wrong account; the gate is deliberately louder than demo |

### Known Limitations

- History is **bars, not ticks**: no tick density, no real POC, no volume (`volume` is `0` on every frame).
- Training features from history are structure-only; 5s ohlc4 rows are `broker_5s`, derived 60s ticks are `candle_derived`, and neither is an observation.
- Scrollback depth is whatever the platform serves; the report shows the oldest bar reached.
- Demo and live execution exist: a signal can place one Blitz order and settle from the broker. Live is pinned to `execution.live_balance_id`; the owner chose no loss cap, so the persistent day ledger is the only daily record.
- The live `positions` reply has not been captured with an open entry; adoption depends on `external_id` or the nested raw event and halts if it cannot resolve one.
- Awaiting `buy` pauses the tick loop for roughly the confirmation latency; the gap is logged but not yet compensated.
- Blitz has a 30-second expiry floor; a one-second contract is not offered by this broker.
- A dataset, training, and evaluation pipeline exists (`tools signal dataset|train|evaluate`), but no IQ-trained artifact has been validated on held-out live ticks.
- No introduced-model edge on real data has been demonstrated. The shipped cycle package is a wiring and gate check, not evidence.
- The cycle rule report is a baseline with bar-close settlement; it is not a tick-path backtest and not evidence of an edge.
- Single instrument per capture; the lane filters to one `active_id`.
- The page is only observed to stream `candle-generated` for the chart that is open; several subscriptions are supported but live multi-asset streaming is unverified.

See [Limitations and Backlog](docs/system/10_LIMITATIONS_AND_BACKLOG.md).

---

## 9. Documentation Audiences

| Audience | Primary Docs | Purpose |
|----------|--------------|---------|
| Newcomers | `docs/00_ORIENTATION.md` | The four layers, what is proven vs assumed, reading order |
| AI agents and developers | `AGENTS.md` | Source of truth, architecture, commands, decisions |
| Operators | `README.md`, `RUNBOOK.md` | Setup, running, troubleshooting |
| System designers | `docs/system/` | Current architecture and contracts, including the IQ Option API |
| Data and ML researchers | `docs/data/`, `docs/research/` | Contracts, provenance, dataset, labels, OTC caveats |
| Project planning | `docs/planning/active-build-plan.md` | Active milestones and acceptance criteria |
| Everyone | `docs/index.md` | File finder; enforced by `tools/check_docs.py` |

---

## 10. Removed Features and Anti-Patterns

Removed and recoverable from git history: the `engine/` package, root `receiver.py`, `sources/`, `scripts/`, and the `core16-v2` / `amt-v4` feature stack.

Deleted 2026-12-12: the orphaned `config/default.toml` and 16 dead test modules that imported the removed `engine.*` package. `unittest discover` is green again.

Deleted 2026-12-14: `components/` (the duplicate 8765 receiver and its tests), `tools/sync_pocket.py`, `tools/pocket_sync.json`, and `pocket_core/` — the donor code was absorbed into `engines/` and there is no sync contract any more.

### Anti-Patterns

- Describing IQ Option Bot as Pocket Auto v3, or `engines/` as "the vendored engine".
- Importing or transferring Pocket-trained artifacts.
- Training on broker candles when tick-profile features are used at inference.
- Adding a second socket, a second port, or a second capture path; the bridge is the only endpoint.
- Treating a tick subscription as a request the broker answers.
- Treating the payload `volume` field as real traded volume.
- Assuming `at` is a tick timestamp without verification.
- Using future data in features or labels.
- Random-splitting time-series data.
- Retrying a `buy` frame, or sending one without a journaled intent.
- Treating a Blitz expiry as `entry_time + 60` or as the wall-clock minute; the broker sets `exp = created + expiration_size`.
- Lowering `min_ev` or a threshold until trades appear.
- Reporting AUC or accuracy as profitability.
- Mapping a tie or a missing exit to a direction.
- Martingale or loss-doubling without explicit limits.
- Live trading without a risk layer, kill switch, and audit log.
- Hard-coding configuration that belongs in `settings.json`.
- Writing bare `python` or `pytest`; use the virtual environment path.
- Storing credentials, SSIDs, or account data in the repository.
- Describing planned components as implemented.
- Adding or moving a doc without running `tools/check_docs.py`.

---

## 11. Agent Rules

1. **Keep this file current.** Update it when architecture, commands, or decisions change.
2. **Do not overstate the system.** Demo and live Blitz orders work; a validated edge does not. The live path is an owner-authorized trial without a loss cap.
3. **Preserve the tick/candle distinction.** Events are captured; candles are derived.
4. **Record decisions.** Add a row to the decision log and a change-log entry; mark superseded rows rather than deleting them.
5. **Use copy-paste-ready PowerShell** with the virtual environment path.
6. **Run tests after changes:** `.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v`.
7. **Keep docs organised.** Concepts for why, data for what, system for how, research for history.
8. **Use status labels.** `Status: Current`, `Status: Planning`, or `Status: Historical`. `Current` means runnable today.
9. **Run the documentation checker.** `tools/check_docs.py` must exit `0` after any doc change. It also rejects stale references in `Current` docs.
10. **No lookahead.** Feature and label code must be causal by construction.
11. **No secrets in the repo.** `.env` and credentials stay local.
12. **No live execution without the gate.** See `docs/system/09_MODEL_VALIDATION.md`.
13. **Never replay in-sample probabilities.**
14. **Never map a tie or missing exit to a direction.**
15. **Use the absorbed event trigger directly.** Do not add the donor's `ModelRunner`, arbiter, or a second signal path.
16. **`iqoption_api/` owns the browser socket.** Tick consumers subscribe; they do not open sockets or ports.
17. **Collect history by scrolling.** Do not add a send path for history; the page already asks for it.
18. **Candles are canonical.** Never delete `candles-*s.csv`; derived ticks are reproducible.
19. **Never call derived ticks observations.** `candle_derived` rows use `ohlc4-v1`; 5s bar expansions carry `provenance=broker_5s` and `ohlc4-5s-v1`. Neither is a tick print.
20. **Capture through `tools history_data harvest`.** Do not add a second capture path or bind the bridge twice.
21. **Every wire-protocol claim cites a fixture hash.** No guessed frame names.
22. **Journal the order intent before sending.** Never retry a `buy` frame.
23. **Keep paper risk fixed.** One open trade, fixed stake, no martingale, no sequence tracker.
24. **Wait for live warmup.** Do not replay historical ticks to fake readiness.
25. **Keep `broker_seed` and `candle_derived` distinct** in every dataset and artifact.
26. **Pin the feature schema in every model manifest.** A schema or engine change invalidates old artifacts.
27. **Blitz only, demo first.** The live path exists behind a pinned balance id and `--i-understand-live`; it still has no validated edge and no loss cap. Never weaken those checks.

---

## 12. Change Log

| Date | Change | Author |
|------|--------|--------|
| 2026-11-18 | Replaced the generic agent template with the project-specific guide | Documentation agent |
| 2026-11-19 | Introduced `runner.py` and the `engine/` package | Implementation agent |
| 2026-11-21 | Documented streaming persistence, candle-close inference, and model manifests | Documentation agent |
| 2026-12-12 | Added the `pocket_core` vendored snapshot and allowlist sync tool | Implementation agent |
| 2026-12-12 | Added the paper lane: typed settings, IQ market/signal/storage/telemetry engines, paper execution | Implementation agent |
| 2026-12-12 | Corrected the documentation set: IQ Option Bot is not Pocket Auto v3; IQ owns its data, dataset, and models; Blitz-only direction; `iqoption_api` boundary; removed stale deleted-code references | Documentation agent |
| 2026-12-12 | Flattened the package layout to root-level `settings.py` and `engines/`; added the `tools` CLI hub and `tools/history_data` CSV recorder; added the dataset store; deleted dead `engine.*` tests and the orphaned TOML config | Implementation agent |
| 2026-12-12 | Added the `iqoption_api` session boundary, browser frame capture (both directions), and date-range broker history with session-window filters, checkpoints, merge, and split | Implementation agent |
| 2026-12-12 | Made the asset name the identity: `asset.symbol`, a generated `asset_names.json` registry, name-based tick filtering, and `history_data assets` extraction | Implementation agent |
| 2026-12-13 | Simplified the history tool to `harvest` + `status`; deleted live capture, fetch, probe, review, and the `iqoption_api` scaffold; candles are canonical and ticks are derived | Implementation agent |
| 2026-12-13 | Added friendly time windows to `harvest` (`--from yesterday`, `--from friday-close`, `--last 12h`) with coverage reporting | Implementation agent |
| 2026-12-13 | Added a reverse command channel (server → extension) and a one-pan experiment (`--pan-once`) to test whether the chart accepts synthetic input | Implementation agent |
| 2026-12-13 | Synthetic panning failed on the WebGL chart; added `--request-once`, which sends the page's own `get-candles` frame (paged by `from_id`/`to_id`) through the extension socket | Implementation agent |
| 2026-12-13 | Confirmed the broker answers our requests; added `--backfill`, which pages below the oldest stored candle id until the target or the start of history | Implementation agent |
| 2026-12-13 | Sanitised asset folder names (`US2000:N` → `US2000_N`) and made backfill grow its batch size adaptively up to `--max-count` | Implementation agent |
| 2026-12-13 | Added `--capture-trade`: records one manual demo order and reports the buy frame, its reply, and the position events — the evidence base for execution | Implementation agent |
| 2026-12-13 | Captured a real 30s Blitz order and built `iqoption_api/` + `tools trade` (balance, positions, buy, watch) with a shared extension bridge, demo-only limits, and a journal-before-send order flow | Implementation agent |
| 2026-12-13 | Made `trade balance` and `trade positions` request state explicitly (`internal-billing.get-balances`, `portfolio.get-positions`) instead of waiting for pushed frames | Implementation agent |
| 2026-12-13 | Placed and settled the first 60-second Blitz orders on demo (call `14538502354`, put `14538504929`); fixed the request-id mismatch that reported a live order as unconfirmed, added stale-price refusal and settlement recovery | Implementation agent |
| 2026-12-13 | Consolidated the investigation surface into `iqoption_api/inspect.py` and `tools trade inspect`; deleted `tools/history_data/trades.py`; added the package reference at `iqoption_api/README.md` | Implementation agent |
| 2026-12-13 | Found the payout source (`trading-params.commissions`, `payout = 100 − commission`), made `profit_percent` quote automatically, added one-shot correction on a rate refusal, measured the 30-second expiry floor, and recorded three winning 30-second demo orders | Implementation agent |
| 2026-12-14 | Moved tick subscription into `iqoption_api/ticks.py` (one bridge, many per-asset subscriptions), replaced `ReceiverFeed` with `BridgeFeed`, deleted `components/` and port 8765, renamed `settings.receiver` to `settings.bridge` (schema 2) | Implementation agent |
| 2026-12-14 | Absorbed the donor Data Engine and both signal engines into `engines/` at `c53f2cb`; deleted `pocket_core/`, the sync tool, the allowlist, and `test_sync_pocket.py`; recorded provenance in `docs/reference/DONOR_ABSORPTION.md` | Implementation agent |
| 2026-12-14 | Added the `signal.engine` lane switch, `engines/signal/lane.py`, a shared `SignalRuntime`, payout-floor startup validation, the cycle `trigger_mode: "bar"` path, and `tools signal report` | Implementation agent |
| 2026-12-14 | Wired the demo execution engine: async execution protocol, `BlitzExecutionEngine`, `ExecutionGuard`, position adoption, broker settlement, `settings.mode` schema 3, `min_payout`, kill switch, and shutdown wait | Implementation agent |
| 2026-12-14 | Added run logging and reporting: `events.jsonl`, `run.log`, `report.json`/`.md`/`.html`, `tools report`, and broker-journal reconciliation | Implementation agent |
| 2026-12-14 | Independent-system pass: donor chain memory deleted; payout raised to 0.86 with a 53.76% gate; strict `positions()` parsing and adoption validation; payout quote staleness; execution exceptions halt instead of escaping; `--min-payout` on `tools trade buy` | Implementation agent |
| 2026-12-14 | Added the canonical live tick store (`engines/storage/ticks.py`, `data/ticks`) written by every paper/demo run, `describe_ticks` in `history_data status`, broker-candle warm-up seeding, and event replay reading the tick-store schema | Implementation agent |
| 2026-12-14 | Added `tools signal` dataset, train, evaluate, and inspect for both engines, the event-package manifest writer (`data/models/{asset}/{version}.json`), and cycle asset identity in package metadata | Implementation agent |
| 2026-12-14 | Extracted `engines/runtime/` (`RunSession`, provenance), decoupled `engines/storage/candidates.py` from signal feature modules, trimmed the donor-only contracts, added the architecture boundary test, and ported the chain-free event decision/calibration/package tests | Implementation agent |
| 2026-12-14 | Switched the active asset to US 2000: cleaned donor data/models/frames, deleted four unimported event modules and the BCH manual config, added the 5s ohlc4 dataset route, the live 5s aggregator, `observation_grid` in the package manifest, and trained/evaluated event package v0 | Implementation agent |
| 2026-12-14 | Enabled the real-money lane: `mode: live`, pinned balance selection, `BlitzExecutionEngine` demo flag, solvency floor, persistent UTC-day ledger, live-scope manifest promotion, `--i-understand-live`, `tools trade quote`, and live tests | Implementation agent |

---

## 13. Last Updated

**2026-12-14 — real-money lane enabled on a pinned real account at $10, live-scope package v0-live, persistent day ledger, no loss cap; US 2000 event lane on a 5s grid**
