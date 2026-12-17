# IQ Option Bot — Agent Guide

Status: Current

> **This file is the single source of truth for any AI agent or developer working in this repository.** Read it fully before making changes. Keep it current when architecture, commands, or decisions change.

---

## Rebuild Status

This repository trades **IQ Option**, not Pocket Option. The previous root `runner.py` and the singular `engine/` package have been intentionally removed from the working tree. Do not restore them or rely on their old commands, `config/default.toml`, `core16-v2`, or `amt-v4`.

The current runnable path is **account-based paper/demo/live**:

- Ticks arrive from IQ Option through the Chrome extension and `iqoption_api/ticks.py`, which turns the bridge's frame stream into per-asset subscriptions.
- `runner.py <account>` consumes subscriptions, runs the signal set selected by that account, and trades according to the runtime flag: normal (`demo`/`live` Blitz orders), `--paper` (local settlement using the account risk), or `--signal-only` (journal signals/risk, no orders).
- `runner.py` exposes `<account>` (run), `check <account>`, `asset-discover <account>`, and `replay <account>`; tools take the account as a positional argument where broker/account state is needed.
- `settings.json` schema 5 holds global lanes, named `signal_sets`, and named `accounts` (`live`, `tournament1`, `tournament2`, `tournament3`, `demo`). `settings.test.json` is a local gitignored full-copy sandbox selected with `--test` on runner commands.

The active build target is the **US 2000 event lane**: 5s bars for training, ticks for live, a trained package, and an account-based real-money path pinned to one account.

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
| **Lane** | One configured asset plus the signal engine that trades it: its own tick subscription, runtime, observation grid, and execution engine. The account (bridge, client, guard, ledger) is shared. | a separate account or a second bridge |
| **IQ Option API** | The private in-repo package `iqoption_api/`: the extension bridge, tick subscriptions, and Blitz order placement. | the donor project |
| **Bridge** | The local socket on `ws://127.0.0.1:{bridge.port}` (default `8766`; one port per account/Chrome profile) that receives broker frames from that profile and can send frames back. | a shared multi-account multiplexer or broker side channel |
| **Tick subscription** | A filter and queue over that one stream for one `active_id`. Does not ask the broker for anything. | a broker subscribe request |
| **Absorbed engine** | Donor code copied once into `engines/`; now IQ-owned and editable. | an installed dependency |
| **Concept donor** | Pocket Auto v3: a design source we borrow from. | an upstream of this repository |
| **Candidate event** | One evaluated setup the Signal Engine proposed. | a placed trade |
| **Blitz round** | A rolling binary contract that expires `created + expiration_size` seconds after the broker accepts it. | a wall-clock minute boundary |
| **Paper trade** | A locally recorded trade with local-tick settlement. No broker order. | a demo or live order |

---

## 2. What This System Does

Four layers, in order:

1. **Tick ingress** — a Chrome extension forwards IQ Option WebSocket frames to a bridge, which validates the envelope, stamps `received_at`, and fans ticks out to per-asset subscriptions. Unique to this repository.
2. **Data Engine** — `engines/data/` turns ticks into clock-aligned candles, tick profiles, and a market snapshot. Concept borrowed from the donor project.
3. **Signal Engine** — `engines/signal/` evaluates the snapshot and proposes candidate events. Concept borrowed from the donor project.
4. **Execution Engine** — `iqoption_api/` places Blitz orders through the extension bridge, one per lane; `engines/execution/` selects paper, demo, or live settlement and holds the shared portfolio guard.

A run is a set of **lanes**, one per asset in `settings.lanes`. Each lane owns a tick
subscription, a signal runtime, an observation grid, and an execution engine; the
account is shared. A command — an order, an account request — is sent to exactly one
tab: the one whose chart streams that `active_id`.

**Implemented but unproven:** a real-money Blitz path on a pinned account with a fixed stake by default (optional payout-aware martingale ladder, disabled by default), one position per asset, a payout floor, a kill switch, and a persistent day ledger. **Not implemented:** a complete risk manager (the owner disabled the loss cap), instrument *rotation* (adding a lane is a config edit, removing one mid-run is not), and any demonstrated edge on real data. Never describe this as a working trading bot.

Trading is **Blitz only**: a rolling contract that expires `created + expiration_size` seconds after the broker accepts it. Start on the demo account.

---

## 3. Repository Layout

```text
iqoption-bot/
├── runner.py                       # <account> | check | asset-discover | replay; --lane-set/--lanes/--lane
├── bridge_daemon.py                # Per-account bridge daemon process (auto-started; stopped by tools bridge stop)
├── settings.py                     # Typed schema 5 loader: catalog lanes, signal_sets, lane sets, accounts
├── settings.json                   # lanes, signal sets, accounts (live, tournament1-3, demo), execution, playbook, storage
├── settings.test.json              # local gitignored full-copy sandbox selected by --test
├── asset_names.json                # Generated asset registry: active_id -> name + metadata
├── config/
│   ├── manual/
│   │   └── {asset}/                 # per-asset search-policy.json; feasible profiles written by search
│   └── playbooks/
│       ├── v1/                     # historical frozen bundle only; runtime rejects it
│       ├── v2/                     # ACTIVE hard-cut bundle: playbook, scorecard, bands, manifest, examples
│       └── matcher-policy.json     # v2 policy: global 8-band fallback, vetoes, conviction/sizing weights
│   └── lane_sets/                  # Static lane sets referencing catalog symbols (non_otc.json, otc.json)
├── iqoption_api/                   # Bridge, tick subscriptions, protocol shapes, Blitz orders
│   ├── daemon.py                   # BridgeDaemon: extension tabs + IQ_RUNNER fanout/routing (one per account/port)
│   ├── runner_client.py            # RunnerBridgeClient/CoordinatorProxy (IQClient/TickFeed-compatible)
│   ├── transport.py                # ExtensionBridge base: sockets, per-tab clients, command routing, port checks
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
│   ├── execution/                  # Protocol, paper engine, portfolio, guard, settlement
│   ├── risk/                       # Fixed stake and payout-aware martingale ladder
│   ├── runtime/                    # RunSession identity/journals/report, runner registry, daemon service/coordinator
│   ├── storage/                    # Runs, journals, candidates, tick store, dataset writer
│   └── telemetry/                  # Heartbeat and event lines
├── tools/                          # CLI hub: python -m tools <command>
│   ├── __main__.py
│   ├── bridge/                     # Bridge daemon lifecycle: status|start|stop
│   ├── eval_trade/                 # Trade/candidate reconstruction (read-only offline)
│   ├── history_data/               # Data acquisition: harvest <account> | status
│   ├── martingale/                 # Ladder calc | set <account> | show <account> | reset <account>
│   ├── runner/                     # Active runner status | stop <account> | stop --all
│   ├── signal/                     # report | dataset | train | evaluate | inspect (no account)
│   ├── trade/                      # Blitz orders: <account> balance | positions | quote | buy | watch | inspect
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
- The Chrome extension from `chrome-extension/` loaded unpacked, with the bridge port set per Chrome profile.

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
.\.venv\Scripts\python.exe tools\install_hooks.py
```

`install_hooks.py` points `core.hooksPath` at `.githooks/` so the documentation checker runs before each commit. Check with `--status`; remove with `git config --local --unset core.hooksPath`.

### Accounts and environments

`settings.json` declares five accounts, all using `signal_set: manual` with the three pinned aggressive profiles (`XAUUSD_op`, `US2000_N`, `USOUSD_op`) and `playbook.mode: shadow`:

| Account | Broker identity | Kind | Balance ID | Port | Stake / max open |
|---|---|---|---:|---:|---|
| `live` | REAL ACCOUNT | live | `12633665` | 8766 | fixed $1; max 1 |
| `tournament1` | old live1 / New Year Global Tournament | live | `1178575504` | 8767 | fixed $1; max 2 |
| `tournament2` | TOURNAMENT IQ LAUNCH | live | `1178610277` | 8768 | account-level martingale base/levels $3/$7/$15/$33 (max 4), reset on bust; configured max 3 |
| `tournament3` | TOURNAMENT WEEKEND TREAT | live | `1178610290` | 8769 | fixed $1; max 4 |
| `demo` | PRACTICE ACCOUNT | demo | `108121381` | 8777 | fixed $1; max 4 |

**17-lane catalog and lane sets.** `settings.json` `lanes` is now the global catalog of 17 assets: 10 non-OTC (`EU50_N`, `FR40_N`, `GER30_N`, `UK100_N`, `HK33_N`, `US2000_N`, `XAUUSD_op`, `USOUSD_op`, `AXY`, `BTCUSD_op`) and 7 OTC (`DOTUSD_OTC`, `LTCUSD_OTC`, `SOLUSD_OTC`, `ETHUSD_OTC`, `TRON_OTC`, `XPTUSD_OTC`, `COFFEE_OTC`). Only `US2000_N`, `XAUUSD_op`, and `USOUSD_op` are tradable (pinned aggressive manual profiles); the new 14 lanes have `collect_only: true` and no profiles. `US30_N`, `US100_N`, and `DXY` are dropped from active lanes (archived data/configs remain). Static lane-set files under `config/lane_sets/` reference catalog symbols: `non_otc` (10 lanes, 3 trading) and `otc` (7 lanes, all collect-only). Max 10 lanes per runner. CLI selection on `run`/`check`/`replay`: `--lane-set NAME_OR_PATH` (once), inline `--lanes A,B,C`, or repeatable `--lane A --lane B`; lane-set and inline forms are mutually exclusive; unknown/duplicate/empty symbols, >10 lanes, or a bare run against a >10-lane catalog fail. Lane set path/SHA-256 and selection source are recorded in settings hash, run metadata, active-run registry, and status. `tournament2` has `max_open_trades: 3`; effective `execution.max_open_trades` is clamped to the selected trading lanes (all-collect-only runs get 0 trading slots; configured max is kept as `configured_max_open_trades`).

**Bridge daemon and account coordinator.** `bridge_daemon.py` is one detached process per account/bridge port, auto-started by the first runner, `tools trade`, `tools history_data harvest`, or `runner.py asset-discover`; it stays alive until explicit `tools bridge stop [account]`. One Chrome profile per account connects extension tabs to the daemon; runners/tools connect to the same root WebSocket with an `IQ_RUNNER` hello (no extension protocol change). The daemon owns the extension socket, frame memory, `active_id` subscription fanout, duplicate broker-frame guard, command routing to one owning tab, and canonical tick collection for every configured catalog asset it sees streaming (including lanes no runner selected), written to `data/ticks/{symbol}/{UTC-day}.csv` (`provenance=live`) under per-asset collection leases (`data/trade/asset-collectors/`). Runner-side tick stores are read-only in daemon mode. The daemon hosts the account coordinator: per-asset/account trading locks, shared open/pending registry and max-open limits, account/lane martingale ladder state loaded from existing `data/trade/martingale-state.json`, guard halt/kill-switch propagation, serialized order admission/journal/settlement updates, and atomic live day-ledger folds (existing ledgers loaded without reset). Runner clients subscribe by `active_id` only (no tab binding); non-tick account/response frames are delivered to all runners. `IQ_CONTROL stop` from the extension broadcasts to all runners on the account and writes the account stop marker.

Runner lifecycle: every runner registers its own file under `data/trade/active-runners/<port>/<run>.json` with run/lane-set metadata; `tools runner status` lists every run and lane set on every port. Account stop (`tools runner stop <account>`) writes one account marker that stops all runners for that account; the marker persists until the next run start so the first exiting runner does not erase it for others. Extension `IQ_CONTROL stop` also broadcasts to every connected runner on the daemon port. `tools bridge status|start|stop` inspect/start/stop daemons (registry under `data/trade/daemons/<port>.json`, heartbeat and collection/coordinator summary). Multi-run daemon status combines all runner runs (`runner_runs`, `runner_count`, `lane_sets`) plus daemon collection/coordinator state for the extension popup. Warm-start reads the most recent 8 contiguous completed live candles from `data/ticks/{asset}` (same asset, ending immediately before the current minute) and seeds the runtime with their real tick profiles, skipping the ~7-minute warm-up after a quick restart; if no recent contiguous live data exists it falls back to broker-seed history then normal live warm-up.

```powershell
# Normal trading for an account (runner sends Blitz orders; no confirmation flag)
.\.venv\Scripts\python.exe runner.py demo
.\.venv\Scripts\python.exe runner.py live
.\.venv\Scripts\python.exe runner.py tournament2

# Runtime modifiers: local paper settlement, or signal-only journaling
.\.venv\Scripts\python.exe runner.py live --paper
.\.venv\Scripts\python.exe runner.py tournament2 --paper
.\.venv\Scripts\python.exe runner.py live --signal-only

# Local untracked sandbox copy (settings.test.json) for experiments
.\.venv\Scripts\python.exe runner.py demo --test
.\.venv\Scripts\python.exe runner.py check tournament2 --test

# 17-lane catalog: select at most 10 lanes per runner (lane set, inline, or repeatable --lane)
.\.venv\Scripts\python.exe -m tools bridge start tournament2
.\.venv\Scripts\python.exe runner.py tournament2 --lane-set non_otc
.\.venv\Scripts\python.exe runner.py tournament2 --lane-set otc
.\.venv\Scripts\python.exe runner.py check tournament2 --lanes US2000_N,XAUUSD_op,USOUSD_op
.\.venv\Scripts\python.exe runner.py check tournament2 --lane US2000_N --lane XAUUSD_op
.\.venv\Scripts\python.exe -m tools bridge status
.\.venv\Scripts\python.exe -m tools bridge stop tournament2

# Bare runner lists known accounts and exits non-zero; bare run with a >10-lane catalog fails
.\.venv\Scripts\python.exe runner.py
```

`--paper` and `--signal-only` are mutually exclusive parameters on the account command. There is no `--settings` flag and no live confirmation flag. `--test` is accepted only by runner commands and selects the local gitignored `settings.test.json` full copy (same accounts/records; edit it for experimental risk or signal sets). Tools read `settings.json`.

### Data collection

History is collected on demand: open the chart, scroll, run one command, press Ctrl+C.

```powershell
# harvest on an account's bridge port; Ctrl+C parses and stores everything
.\.venv\Scripts\python.exe -m tools history_data harvest demo

# what is stored (no account needed)
.\.venv\Scripts\python.exe -m tools history_data status
```

Output lands in `data/history/assets/{asset}/` as `candles-{size}s.csv` (`broker_seed`) and `derived-ticks.csv` (`candle_derived`).

The history tool, trade tool, `asset-discover`, and runner are daemon clients for the account's bridge port from `settings.json` (`live` 8766, `tournament1` 8767, `tournament2` 8768, `tournament3` 8769, `demo` 8777); they auto-start the port's daemon if needed and do not bind the port themselves. One daemon and one Chrome profile own each port; multiple runners (for example the `non_otc` and `otc` lane sets) and multiple extension tabs can share that account/daemon. `tools history_data harvest` receives frames through the daemon capture client.

### Trading and inspection tools

```powershell
# Account balances, positions, quote (positional account)
.\.venv\Scripts\python.exe -m tools trade balance tournament2
.\.venv\Scripts\python.exe -m tools trade positions tournament2
.\.venv\Scripts\python.exe -m tools trade quote tournament2 --asset US2000_N

# print the exact frame, send nothing
.\.venv\Scripts\python.exe -m tools trade buy demo --asset US2000_N --direction call --dry-run

# one order and wait for settlement
.\.venv\Scripts\python.exe -m tools trade buy demo --asset US2000_N --direction call --stake 1 --size 60 --watch

# settle an order placed earlier
.\.venv\Scripts\python.exe -m tools trade watch demo --option-id <id>

# explain a recorded log
.\.venv\Scripts\python.exe -m tools trade inspect demo
```

Safety: pinned account balance, one position per asset, account max-open and stake caps, kill switch at `data/trade/KILL` (global) and optional per-account kill path. `--dry-run` prints the exact frame and sends nothing. Order journals and day ledgers are per account (`data/trade/{account}-orders.jsonl`, `data/trade/{account}-ledger/`); ticks, candidates, and decisions are shared by asset.

```powershell
# Validate one account (settings, every lane's calibration/packages, executor, engine)
.\.venv\Scripts\python.exe runner.py check demo
.\.venv\Scripts\python.exe runner.py check live
.\.venv\Scripts\python.exe runner.py check tournament2

# Inspect active runners / request graceful stop (writes STOP marker)
.\.venv\Scripts\python.exe -m tools runner status
.\.venv\Scripts\python.exe -m tools runner stop tournament2

# Discover every active_id on an account's bridge port
.\.venv\Scripts\python.exe runner.py asset-discover demo --seconds 60

# Martingale ladder tools are account-scoped
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1
.\.venv\Scripts\python.exe -m tools martingale set tournament2 --stake 5 --enable --dry-run
.\.venv\Scripts\python.exe -m tools martingale show tournament2
.\.venv\Scripts\python.exe -m tools martingale reset tournament2 --asset US2000_N

# Deterministic fixture replay (always paper, primary lane)
.\.venv\Scripts\python.exe runner.py replay demo --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay

# Bounded session: stops cleanly after 10 minutes
.\.venv\Scripts\python.exe runner.py demo --paper --seconds 600

# Manual v2 profile search and validation (neutral shared v2; profile-local calibration)
.\.venv\Scripts\python.exe -m tools manual search-profiles --asset XAUUSD_op
.\.venv\Scripts\python.exe -m tools manual validate-profiles --asset XAUUSD_op

# Offline signal/playbook/manual/report tools need no account
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N
.\.venv\Scripts\python.exe -m tools playbook verify --version v2
.\.venv\Scripts\python.exe -m tools manual journal --run latest --format md
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56"
```

### Signal sets and manual mode

- **Trained set** (`trained_v4`, `trained_v4_live`): inline `packages` map per lane; payload schema 6/7 kept; legacy v4 packages keep the six-family universe unless `event2_continuation` metadata opts in.
- **Playbook v2 hard cut** (active; `playbook.version: v2`, statuses `production`/`watch`/`excluded`): `config/playbooks/v2/` is **neutral**: ten production families, a deterministic five-axis integer scorecard (max 15; `context` 3, `trigger` 1, `structure` 2, `volatility_session` 1, `path_180s` 8), and the canonical 8-band schema. The shared bundle contains **no probability table, no score offsets, and no gold evidence**; asset calibration lives in each pinned manual profile's `calibration` block (`probabilities_by_total`, `family_offsets`). Manual probability is reproduced by hand: component points -> axis points -> profile family offset -> profile probability lookup; EV/edge are computed after probability and `risk_expectancy` is not a scorecard input. Legacy `v1` files remain historical only; runtime rejects non-v2 bundles and shared bundle validation rejects embedded asset calibration/offsets/evidence.
- **Probability-band admission**: canonical 8-band vocabulary (one deny + seven action bands) with fixed schedule: `below_breakeven` (deny, cap 1.0), `edge_low_1/2/3` (allow_fixed, cap 1.0), `edge_moderate_1` (cap 1.25), `edge_moderate_2` (cap 1.5), `edge_high_1` (cap 1.75), `edge_high_2` (cap 2.0). `config/playbooks/matcher-policy.json` (schema 2.0.0) carries the neutral global fallback thresholds `0.0, 0.537634, 0.555, 0.57, 0.585, 0.60, 0.62, 0.65`. Manual profiles pin canonical 8-band thresholds explicitly and **never below break-even** (`edge_low_1 >= 0.537634`); profile thresholds are asset/risk-derived in the profile, not in the shared bundle. Bands affect admission and dynamic caps only; no cooldown coupling. Manual mode is hard-gated by its active 8-band table (`below_breakeven`/unknown deny, `edge_low_*` fixed only, higher bands allow dynamic caps) and requires playbook matcher `shadow` or `enforce` (`off` denies every manual candidate).
- **Manual set** (`manual`): when a pinned profile exists, `profiles.<symbol> -> path` resolves one static v2 profile per asset with its own asset-specific `calibration` block (day-blocked discovery Beta-Binomial/PAVA table plus stability-gated per-family integer offsets `-3..+3`), canonical fixed break-even 8-band ladder, `condition_risk`, context gate, cooldown, and all ten families. No registry, router, auto-route, hysteresis, or mid-run profile switching. Each of the five assets has its own `config/manual/{asset}/search-policy.json`; `tools manual check-search --asset <asset>` is the read-only preflight. Active hours are schedule-aware from the asset coverage source: discovery/holdout from each asset's source synthetic tick corpus and live validation from the live tick store, counting only scheduled-open UTC hours with at least one tick. Runtime and offline simulation share pure scoring/band/veto/cooldown/cautious-condition helpers (`manual_decision.py`, `condition.py`). The legacy offline fit/backtest commands and `config/manual/scoring.json` were removed. Family offsets use `family_offset_mode: stable`: offsets are selected across day-blocked folds and accepted only when the same nonzero value repeats in >=3 folds, support spans >=3 discovery days, and Brier gain >=0.002; unstable offsets are forced 0. The preflight audit requires the final table to reach break-even, OOF high-tail (`p >= 0.537634`) support of >=30 decided rows across >=2 discovery days, realized OOF high-tail win rate >= break-even, and stable offsets; search refuses to run when the gate fails. Current preflight passes for all five assets; feasible discovery-search outputs and one-shot validation reports live under `config/manual/{asset}/` and `data/analysis/manual/{asset}/`. All five committed accounts now use `manual` with pinned aggressive profiles for the four active lanes; DXY was removed from active `lanes` because no feasible profile exists.
- **Condition risk envelope** (`engines/risk/condition.py`): static per-condition policies (`allow` / `cautious` / `wait`) on causal condition keys (`volatility.state`, then `+auction_state.label`, then `+walk_relation`). `cautious` raises floors, fixed-only (no martingale/dynamic amplification), extends cooldown; `wait` blocks new entries and records hypothetical 60s shadow outcomes. Realized condition drawdown/losing-streak breaches move that condition to wait; recovery uses a shadow posterior-confidence rule. Condition risk state changes at runtime, never the profile/calibration/wiring. Decision journal rows carry `condition`.
- **Trained session**: existing trained risk profiles (`config/risk/{asset}/risk-v1.json`) were left untouched; they carry no probability_bands and use the global v2 8-band fallback. New trained risk profiles may pin their own canonical 8-band table. Regression package probability remains canonical for trained admission; the rubric probability is journaled separately when an asset calibration is available, and model/manual disagreement uses the rubric probability when present. With the neutral shared scorecard there is no shared rubric probability table; trained decisions use the trained probability override.
- **Playbook shadow is order-neutral**: it logs `playbook_decision`; only `enforce` uses scorecard ranking/conflict gates.
- Signal-only execution tracks hypothetical 60s settlements so fixed/martingale/dynamic risk sequences advance without orders.

### Tests and documentation

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
.\.venv\Scripts\python.exe tools\check_docs.py
```

### Extension

1. Open `chrome://extensions`, enable Developer mode.
2. **Load unpacked**, select `chrome-extension/`.
3. Open or reload an IQ Option page. The forwarder reconnects every two seconds and queues up to 2000 frames while disconnected.

Extension v1.12 requires an explicit per-Chrome-profile **Bridge port** selection (stored in `chrome.storage.local` as `iqBridgePort`; popup shows a top **Bridge port** card and footer/header port). The extension does **not** auto-connect until a port is set. It connects to `ws://127.0.0.1:<port>` rather than `localhost` so IPv4-bound bridges work on macOS. One Chrome profile/user-data-dir per account owns one bridge port: `live` 8766, `tournament1` 8767, `tournament2` 8768, `tournament3` 8769, `demo` 8777. The popup shows a **Runner process** card (account, PID, port, run ID, mode/signal set, stake mode, start time, heartbeat age/stale state, and `runner_runs` multi-run list with lane sets/halt state), a **Data collection** card with daemon collection aggregate and per-asset tick/written/status/last-tick age, separates `NO RUNNER LISTENING` / `BRIDGE CONNECTED / NO RUNNER` / `RUNNER OFFLINE`, reports bridge connection errors, and has a **Stop account runners** button that sends `IQ_CONTROL stop` over the bridge. Runner heartbeat consumes stop markers (`data/trade/STOP`, `data/trade/{account}.stop`) and extension control, registers per-run metadata under `data/trade/active-runners/<port>/<run>.json`, waits for settlement before exit, and never stops the daemon (explicit `tools bridge stop` does that). Operator state is versioned under `iqOperatorStateV2`; legacy `iqOperatorStateV1` and `iqTabBridgePortsV1` session keys are cleared. For macOS, use separate `--user-data-dir` instances to prevent Chrome profiles from merging. After changing the extension or port, reload the extension and page in that profile. Deleting the old tick forwarder means an already-loaded copy must be reloaded before the lane can see ticks.

---

## 5. Architecture

```text
IQ Option Traderoom
  -> chrome-extension/inject.js      (MAIN world; observes the page WebSocket)
  -> window.postMessage              (source = IQ_CAPTURE, direction = in | out)
  -> chrome-extension/content.js     (validated forwarder, reconnect + queue)
  -> ws://127.0.0.1:<bridge.port>    (default 8766; configured per Chrome profile)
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

`settings.json` is a single typed document validated by `settings.py` (schema 5). Unknown keys, wrong types, and unsafe modes raise `SettingsError`. `settings.test.json` is a gitignored full copy selected by runner `--test`; tools read `settings.json`.

| Section | Key | Meaning |
|---------|-----|---------|
| — | `schema_version` | `5` (account-based; old schema 3/4 files are rejected) |
| `lanes[]` | `symbol`, `active_id`, `display_name` | Global asset identity (one lane per asset; all accounts use the same lanes) |
| `lanes[]` | `min_tick_size`, `pip_size` | Asset tick facts measured from that asset's live tick store; override calibration fallback maps |
| `lanes[]` | `schedule` | Optional weekly market-hours schedule (UTC offset, buffer, weekly windows) |
| `lanes[]` | `collect_only` | `true` for the 14 data-collection-only lanes; needs no profile and places no orders |
| `config/lane_sets/*.json` | `schema_version`, `name`, `description`, `lanes` | Static lane selection referencing catalog symbols (max 10; tracked; path+SHA-256 recorded) |
| `signal_sets.<name>` | `engine`, `mode` | `event_driven` or `cycle_driven`; `manual`, `trained`, or `rule` |
| `signal_sets.<name>` | `payout_floor`, `reentry_chain`, `signal_cooldown_seconds` | Set-level signal policy (set-level only) |
| `signal_sets.<name>` | `packages` | Trained set: symbol -> trained manifest pin (e.g. `data/models/US2000_N/v4.json`) |
| `signal_sets.<name>` | `profiles` | Manual set: symbol -> pinned static v2 profile path (e.g. `config/manual/XAUUSD_op/balanced.json` when a feasible search writes it); mirrors trained `packages` |
| `signal_sets.<name>` | `calibration_path` | Direct calibration file for legacy/rule/cycle sets |
| `accounts.<name>` | `kind`, `balance_id`, `bridge_port`, `signal_set` | Environment: account kind (`demo`/`live`), pinned balance id (committed), bridge port, signal set |
| `accounts.<name>` | `stake`, `stake_mode` | Account stake and `fixed`/`martingale`/`dynamic` (must agree with risk blocks) |
| `accounts.<name>` | `max_open_trades`, `max_open_trades_per_asset` | Account-wide and per-asset position caps |
| `accounts.<name>` | `journal_path`, `day_ledger_root` | Per-account broker order journal and day ledger root |
| `accounts.<name>` | `kill_switch_path`, `martingale`, `dynamic_stake` | Optional per-account kill file and risk mode blocks (fixed/martingale/dynamic mutually exclusive) |
| `bridge` | `host` | Bridge host (`127.0.0.1`); ports live on accounts |
| `execution` | `payout`, `min_payout`, timings, `kill_switch_path` | Global execution defaults: paper payout, payout floor percent, settlement/cooldown timings, global kill switch |
| `playbook` | `enabled`, `version`, `mode`, `policy_path`, `scorecard_path`, `allow_statuses` | Global static matcher config: `version` must be `v2` (hard cut); `mode` `off`/`shadow`/`enforce`; allowed statuses `production`/`watch`/`excluded` (default `["production"]`); policy path `config/playbooks/matcher-policy.json` |
| `storage` | `data_root`, `run_root`, `ledger_root`, `model_root`, `manifest_root`, `history_root`, `datasets_root`, `tick_root`, `payout_root`, `decision_root` | Local artifact roots; market/decision records shared, order records per account |
| `telemetry` | `heartbeat_seconds` | Heartbeat interval |
| `reporting` | `enabled`, `markdown`, `html` | Report outputs |

Runtime modifiers (`runner.py`): `<account>` normal trading (`demo`/`live` per account kind); `--paper` local settlement using the account lanes/risk (`mode=paper`); `--signal-only` journals signals/risk with no orders (keeps account kind); `--paper` and `--signal-only` are mutually exclusive. `--test` selects `settings.test.json`.

Manual configuration layout: `config/manual/{asset}/search-policy.json` is the frozen per-asset v2 search/validation policy for each of `XAUUSD_op`, `US2000_N`, `USSPX500_N`, `USOUSD_op`, `DXY` (splits, tier constraints, calibration method, schedule-aware active-hour coverage source). Discovery/holdout coverage uses the asset's source synthetic tick corpus and live validation uses the data tick store; an active hour must be scheduled-open and contain at least one tick. The legacy `config/manual/scoring.json` and old offline fit/backtest commands were removed. v2 profiles live at `config/manual/{asset}/{conservative,balanced,aggressive}.json` and include only v2 fields (`calibration`, canonical fixed `probability_bands`, `band_derivation`, `condition_risk`, context gate, `signal_cooldown_seconds`, all ten `allowed_families`, `fit_metadata`). Search writes profile files only and never edits `settings.json`; validation is read-only. Preflight: `tools manual check-search --asset <asset>`. All five committed accounts use `signal_set: manual` with pinned aggressive profiles for the three active lanes (XAUUSD_op, US2000_N, USOUSD_op); DXY has no feasible profile and is not an active lane. No router or mid-run switching exists.

v2 playbook configuration layout: `config/playbooks/v2/{playbook.json,scorecard.json,bands.json,manifest.json,examples/worked_example.json}` is a neutral bundle (hashes include bands; runtime requires schema 2.0.0). It carries deterministic axes, ten families, and canonical 8-band fallback metadata only — no asset probability table, no family offsets, and no asset evidence. `config/playbooks/matcher-policy.json` schema 2.0.0 carries the canonical global 8-band fallback plus derived matcher policy. `tools playbook build-v2` rebuilds/freezes the neutral bundle; `tools playbook verify --version v2` verifies hashes; `tools playbook explain --input <row-or-worked-example.json> [--profile <profile.json>]` prints the scorecard calculation and optional profile-calibration lookup. Legacy `config/playbooks/v1/` is historical only.

8-band vocabulary (`config/playbooks/matcher-policy.json` global fallback thresholds): `below_breakeven` (0.0, cap 1.0, deny), `edge_low_1` (0.537634, cap 1.0, allow_fixed), `edge_low_2` (0.555, cap 1.0, allow_fixed), `edge_low_3` (0.57, cap 1.0, allow_fixed), `edge_moderate_1` (0.585, cap 1.25, allow), `edge_moderate_2` (0.60, cap 1.5, allow), `edge_high_1` (0.62, cap 1.75, allow), `edge_high_2` (0.65, cap 2.0, allow). Thresholds are canonical probability floors; score cutoffs are derived and displayed per profile. Manual profiles pin canonical 8-band thresholds and must never set `edge_low_1` below break-even (`0.537634`); `tools/manual/search.py` searches profiles on discovery-only day-blocked OOF calibration and refuses to relax the floor. Manual mode is hard-gated by its active 8-band table: `below_breakeven` or unknown denies; `edge_low_*` fixed-stake only; dynamic stake caps only at higher bands. Trained mode keeps its package threshold as the primary gate; bands are journaled (`probability_band`) and cap dynamic stake; the rubric probability is recorded separately (`rubric_probability`) when a calibration is available. The old 5-point `manual_probability_bucket` and old 4-band ids are removed from runtime/journals (old historical rows remain readable).

Account resolution: `load_settings(path, account=name)` resolves the account into the runtime view (`mode`, `lanes` with inline calibration, `execution` with account risk, `bridge` port). The runner requires an account argument; bare `runner.py` prints known accounts and exits 2. Tools needing account state take the account positionally (`trade balance tournament2`, `martingale show tournament2`, `history_data harvest demo`). Replay forces paper mode. A live account requires a pinned `balance_id`; a demo account derives `demo_only`. Dynamic stake requires playbook `shadow`/`enforce` at validation. A global kill switch plus optional per-account kill file are checked before broker starts.

Signal calibration resolution: trained sets inline manifests (live account expects `promotion_scope: live` even with `--paper`; demo expects `paper`); manual sets resolve one pinned per-asset profile directly (`profiles.<symbol>`), loaded once and never swapped; lane tick sizes override calibration maps. `settings_hash` includes the source document plus every referenced profile/manifest file. Order journals and day ledgers are per account; ticks, candidates, and decisions are shared.

No secrets: credentials, SSIDs, and tokens stay out of the repo; pinned balance ids are intentionally committed in `settings.json` by owner decision (schema 5), and `settings.test.json` is gitignored.

## 7. Domain Concepts

| Concept | Definition |
|---------|------------|
| Lane | One asset plus its signal engine: subscription, runtime, observation grid, execution engine. The account is shared |
| Tick event | One accepted live price update forwarded by the extension; not an exchange trade print |
| Tick subscription | A filter and bounded queue for one `active_id` over the shared bridge stream |
| `active_id` | Primary instrument key in the tick payload |
| Client id | The bridge's id for one connected tab; each tab forwards its own chart's frames |
| Command routing | Sending a frame to exactly one client: the tab whose chart streams the `active_id` |
| Portfolio | Account-wide exposure: the shared guard, the open-trade registry, and the day ledger |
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
| 2026-12-14 | Training and backtesting run on a 5s grid; live ticks are aggregated to the same grid (superseded 2026-12-14: ohlc4 expanded to `close-5s-v1`, one observation per bar close) | History has no ticks, but a model trained on 5s bars and served on raw ticks would see different microstructure features. One observation unit keeps train and serve aligned; the tick subscription remains the live source |
| 2026-12-14 | US2000 event lane runs `mode: trained` only; no manual config | The user's target is a trained event model. Manual weights were only a wiring check and are now dead code |
| 2026-12-14 | v0 event package: trained on Dec 7-10 5s data, holdout Dec 11 = 53.87% at 0.86 (EV +0.002, AUC 0.53, 323 trades) | It technically clears the 53.76% gate but the margin is inside noise and the internal folds are weaker (48-54%). It is not evidence of an edge; paper live is the honest test |
| 2026-12-14 | Real money is enabled on one pinned real account whose id lives only in the gitignored `settings.live.json`; $10 fixed stake, `promotion_scope: live` package | Explicit owner decision. The pinned id is mandatory because two real balances are visible and the first non-demo is not stable. Every real order now names the account |
| 2026-12-14 | Live has **no loss cap**; a persistent UTC-day ledger records trades and PnL | Owner decision. The ledger survives restarts so the daily record cannot be erased, and a cap can be added later without changing the settlement path |
| 2026-12-14 | Live requires `--i-understand-live`, an absent kill switch, a real balance holding at least one stake, and scope `live` in the manifest | Startup must be impossible to do by accident or with the wrong account; the gate is deliberately louder than demo |
| 2026-12-14 | Ctrl+C sets a shared stop event; it never cancels the shutdown block | `asyncio.run` cancellation would skip the broker settlement wait and journal flushes. The event lets lanes exit before a new order and the shutdown awaits run to completion; a second Ctrl+C forces exit |
| 2026-12-14 | Shutdown writes a final `status.json`, `summary.json`, and the report, then prints paths and metrics | Leaving `status.json` as `running` and printing nothing made a clean stop look like a crash. The summary is the stable artifact for dashboards |
| 2026-12-14 | A feed with no ticks for 90s warns per lane; the run stops as `feed_stalled` only when **every** lane is silent (a dead bridge). With several lanes, one closed chart marks its own lane `stalled` and the others keep trading | A silent page socket idled a single-asset run for 35 minutes after the last trade, so a dead bridge must end the session. But a quiet asset is normal — its chart may be closed or its session over — and it must not end four healthy lanes |
| 2026-12-14 | The heartbeat drains completed broker settlements without waiting for a tick | A settlement that arrived while the feed was dead sat in the queue until shutdown, so counters and cooldown disagreed with the ledger |
| 2026-12-14 | `settings.assets` is a list of **lanes**; schema 4. `Settings.asset`/`signal` remain the primary lane so single-asset tools keep working, and schema 3 still loads as one lane | Five assets must run together without rewriting every engine: a lane view via `dataclasses.replace` reuses the existing single-asset code path unchanged |
| 2026-12-14 | One process runs every lane: one bridge, one `IQClient`, one `Portfolio`, one run record | Two runners cannot both bind 8766, and a second bridge would be a second broker session. Sharing the client also makes the account-level position count a real gate |
| 2026-12-14 | Commands are routed to **one** client; `send_all` is an explicit broadcast only the history tool uses | Every open tab receives every frame, so `send_all` would inject an `open-option` into each page and could double the order. Routing keys on `active_id` because the bridge already knows which tab streams it |
| 2026-12-14 | `max_open_trades` is account-wide and `max_open_trades_per_asset` is per asset (default 1) | The owner wants independent slots: one position per asset, several assets at once, but never two on the same instrument |
| 2026-12-14 | The guard and the live day ledger are shared; a halt stops every lane; the ledger records a `by_asset` breakdown | Exposure and kill-switch state are account facts, not per-asset facts. Per-lane guards would each believe the account is flat |
| 2026-12-14 | A lane that fails is recorded in `failed_lanes` and stops; the other lanes keep trading. An order failure halts everything | One flaky instrument must not silently end the session, but an uncertain order means the account state is unknown, which does stop everything |
| 2026-12-14 | Five lanes configured: `US2000_N` (1473, trained v0), `XAUUSD_op` (1912), `USSPX500_N` (1470), `USOUSD_op` (1914), `DXY` (2325); the four manual lanes share `config/event_driven.manual.json` | The owner trades these five. Manual mode is the plumbing target; each asset gets its own trained package later |
| 2026-12-14 | `min_tick_size` is the smallest positive step measured in that asset's own live tick store, never coarser; `pip_size` is a round label scale on top of it | The value is a bin *floor* in `max(atr/20, min_tick)`: too coarse distorts profiles, too fine is inert. Live measurement replaced three provisional values — `DXY` was 100× too coarse at 0.001 (it quotes 6 decimals, 0.00001) and `USOUSD_op` 2× at 0.001 (it steps 0.0005) |
| 2026-12-14 | A paper trade id includes its lane symbol (`{run_id}-{asset}-paper-NNNN`) | Five lanes share one run and each engine counts from 1, so identical ids made the report's `trade_id` de-duplication collapse six trades into two |
| 2026-12-14 | Warm-up is ~7 minutes of wall clock on a live chart (7 completed 1-minute profiles), not a tick count | Measured on five live charts at ~1 tick/s: a bounded run shorter than that produces ticks and stores but no signals, which otherwise looks like a broken engine |
| 2026-12-14 | US 2000 event engine v1: `close-5s-v1` grid (one decision per 5s bar close), event schema 6.0.0 without hour features, filter schema 3.0.0 without proxies, directional model predicts win of the rule-chosen direction, filter calibrated by isotonic with EV threshold, no dead band / regime policy / location policy / idle relax, signal cooldown 120s; holdout placed 654 trades at 30.1/h, 50.46% win (CI 46.64-54.28), EV -0.061 | The hour block caused live warm-up starvation and was irrelevant to a 60s contract. The two-model rewire made both models answer the actual contract and removed the static gates that blocked live. The holdout is honest: frequency target met, no demonstrated edge yet; v1 was a regression against v0 and the 5s cadence was rolled back |
| 2026-12-14 | Synthetic tick corpus (`synthetic_5s`) from broker 5s bars with candle-formation scaling; US 2000 returns to tick-driven live and training; package v2, grid `tick` | History has bars, not ticks. Synthetic ticks let the tick-profile engine train on the historical corpus; tick count scales with range/volume (mean 6.5, 2-24 per bar) and every bar OHLC is exact. v2 holdout (synthetic, placement): 812 placed at 37.4/h, 52.59% win, EV -0.022; still unproven, paper run on real ticks is the transfer test |
| 2026-12-14 | Event engine v3: candidate policy `edge_rotation` (rotation events 1, 4, 5 only; events 2 and 3 produce no candidates), package artifact schema 6, v3/v3-live promoted | Data analysis showed events 2 and 3 and all continuation readings were below the 53.76% break-even on every available day, while event 1/4/5 rotation candidates held ~54-55% across days. Restricting the candidate universe produced the first package above the gate on held-out Dec 11: 627 placed at 28.9/h, 58.21% win (CI 54.31-62.01), EV +0.083, +$51.90 at $1; validation folds 56.32%. One synthetic day only; live-tick validation still required |
| 2026-12-14 | Re-entry chains `none`/`chainA`..`chainG` as a calibration setting (`reentry_chain`), default active `chainG`; runtime and evaluator share `ReentryPolicy`; ledger rows carry sequence state and untraded candidates remain labelled shadow trades | Losing streaks cluster by market regime, not event type; strict event alternation failed. Re-entry confirmation lets a chain change conditions by loss depth without stopping trading. chainG holdout Dec 11: 508 placed (23.4/h), 60.63% win (CI 56.32-64.78), +$64.88 at $1, max losing streak 6 and max DD -$12.76 both down from baseline; all-chain grid at `data/event_datasets/US2000_N/v3_edge_rotation/reentry_chain_grid.*`. One synthetic day only |
| 2026-12-14 | Live stake reduced from $10 to $5 per trade by owner request (gitignored `settings.live.json`) | Lower risk per trade on the pinned real account; fixed stake, no martingale |
| 2026-12-15 | Live trial prepared on the pinned real account with **v4-live** (`candidate_policy=full`), **stake $1**, **chainF**, signal cooldown 60s; operator starts the runner manually | Owner wants to test v4 on US 2000 with smaller fixed stake and the best v4 Dec11 chain result; no live order is placed by preparation. Account balance was verified at $8.06 (`type=2`, pinned id in gitignored `settings.live.json`); no loss cap |
| 2026-12-14 | Non-stop runner recovery: feed silence is a wait state (`feed_waiting`, never a shutdown), scheduled-closed startup waits for open with deferred payout, flat open-market silence after 120s asks the owning IQ Option tab to reload via extension background worker (300s cooldown, max 3, then manual recovery), and resume resets market state for fresh warm-up | Last live run stopped at 22:32 local (market open) because the page socket went silent for 300s while the extension stayed connected; scheduled closure was not the cause. Waiting plus controlled page reload keeps the process alive without disrupting open positions; `feed_stalled` remains a warning/report event only. Requires extension v1.1 reload in Chrome |
| 2026-12-14 | Operator status + Chrome extension v1.2 popup: runner pushes a compact `IQ_SYSTEM_STATUS` document over the existing bridge each heartbeat; popup shows overall state, warm-up progress/ETA, blocking gate, session stats, live-day ledger, open trade countdown, feed/bridge/page-socket health, reload acknowledgement, and recent events; reload requests are verified by `IQ_ACK` with an unacked timeout warning; session stats are tracked in Python (settlement outcome/profit) and preserved across feed recovery | The 23:17→23:25 recovery showed the system was healthy but in an unobservable 8-minute warm-up: status showed `null` readiness and a generic rejection, and a silently ignored reload request looked like a successful attempt. The popup makes every wait state and failure visible without reading huge `[STATUS]` lines; session stats and the persistent day ledger are shown separately |
| 2026-12-15 | Event engine v4 (`candidate_policy=full`, events 1–5, rotation + continuation): the shared causal 5-trigger-tick path feature block replaces the old filter and directional feature sets; both directional and filter models are `LogisticRegression`; package schema 7, filter schema 4.0.0, directional path schema 7.0.0; v4 and v4-live packages trained on synthetic Dec7-10 + live train and evaluated against Dec11 + live holdout | The live v3 directional AUC was ~0.52, the old filter selected worse than the raw rules, and the synthetic-trained v3 had no transfer to live ticks. The path feature layer keeps only the last 5 pre-trigger ticks (favorable/approach orientations, ATR3/ATR7/range3 normalization) plus `zone_3` and candidate identity. The package was switched to full event coverage; account was $3.82 below the $5 live stake so no live order can place until funded or stake reduced |
| 2026-12-15 | Signal cooldown default changed from 120s to 60s (`signal_cooldown_seconds`), exposed explicitly in `config/event_driven.us2000.trained.json`, `.live.json` and `.manual.json`; CLI `signal evaluate` now reads the lane calibration cooldown unless `--cooldown-seconds` is passed | The old 120s was a code default that suppressed about 23% of filter-passed candidates; 60s matches one 60s contract plus one contract wait and is operator-tunable through the calibration overlay. Separate from `execution.cooldown_seconds` |
| 2026-12-14 | Asset market schedule `asset.schedule` (UTC offset + weekly local windows + 60s pre-close entry buffer); US 2000 configured as UTC+03:00 local schedule; watchdog ignores scheduled closures and blocks entries during closure/pre-close | User provided US 2000 hours in their UTC+03:00 local time (confirmed by owner): Mon 03:00-23:59; Tue-Fri 00:00-01:00, 02:00-23:59; closed Sat. The 01:00-02:00 local break equals 22:00-23:00 UTC, matching the missing 22:00 UTC hour in stored 5s candles. Sunday is set closed (Monday opens 03:00). Prevents 60s orders spanning the break and feed_stalled falsely stopping during a scheduled closure |
| 2026-12-15 | Gold `XAUUSD_op` v4 path-feature logistic package trained on the synthetic Dec7-10 gold tick corpus (487,339 synthetic ticks from 81,900 5s gold candles, live-profile `tick_size=0.005`): schema 7, filter 4.0.0, directional path 7.0.0, `candidate_policy=full`; paper manifest `data/models/XAUUSD_op/v4.json`; lane switched from manual to `config/event_driven.xauusd.trained.json` with UTC+03:00 weekly schedule; no `v4-live` manifest and no `settings.live.json` change | Owner requested gold trained with v4 on synthetic ticks and demo-first rollout. Synthetic Dec11 holdout: 325 placed, 64.00% win, EV +0.1904, +$61.88 at $1; Dec14 38-minute live holdout: 4 placed, 50.00%, -$0.28 at $1. Synthetic holdout edge is not live-tick evidence |
| 2026-12-15 | Optional payout-aware martingale ladder (`execution.martingale`, disabled by default; 86% floor; configurable `max_level` default 3; `on_bust` default `reset`, `halt` available with `halt_scope` lane/account, superseding `on_bust=halt` default; per-asset persisted state; `tools martingale calc|set|show|reset`); `engines/risk/bust.py` generalized to N levels; fixed stake remains default | Owner requested tunable martingale with arbitrary depth; explicit ladder + payout floor + max_level + bust behavior keeps exposure bounded; tool warns on full exposure and verifies settings before writing |
| 2026-12-15 | Martingale semantics refined: draw keeps the same level and loss streak (no advance/reset); default `on_bust=reset` resets only that asset lane to level 1 and keeps trading; `on_bust=halt` supports `halt_scope=lane` (persisted lane halt, other lanes continue) or `account` (shared guard halts all lanes) | Owner decision: draw is neutral, default bust resets the asset lane, and account-wide halt remains opt-in |
| 2026-12-16 | Added candidate-time context card (`engines/signal/event_driven/context_card.py`, schema 1.0.0) and causal 180s tick-walk helper (`tick_walk.py`): location/auction-state/structure/volatility/180s walk/session/model-opinion sections, deterministic rule ids, missing-value semantics, and optional manual context gate (`context_card.gate` in calibration). Candidate ledger schema 2 persists `context_card` for every event-driven candidate; selected signal contexts carry it; `tools manual inspect|walk|summary` is a read-only offline walk; `eval_trade` renders stored cards; `context_card_feature_vector` exposes causal card features for future trained packages; reconciliation now reports unmatched confirmed live orders (including live open/unsettled orders) | Owner asked for a human-walkable manual signal-selection process over the shared candidate set, starting with the context card and keeping manual/trained data aligned. No live/trained gate behavior changed by default; `config/event_driven.manual.json` enables the conservative `unclear` auction-state veto for future manual runs |
| 2026-12-16 | Added versioned playbook creation tooling (`tools playbook`, `engines/signal/event_driven/playbook.py`, `playbook_scan.py`), context card schema 1.1.0 with causal path features, ten-family candidate universe (`READINGS_BY_EVENT[2]` includes `continuation`), and frozen bundle `config/playbooks/v1/`; scorecard has seven axes (17 max) calibrated on discovery only with quantile axis thresholds, per-axis axis models, and Bayesian-shrunk probability; gates evaluate the playbook + scorecard selected set; global vetoes include unclear state, dead volatility, closed/pre-close, missing 180s walk, continuation after failed breakout, and rotation against strong 180s move without rejection | Owner requested a static, versioned, asset-agnostic playbook across all five assets plus an initial manual scorecard, covering all ten families including the previously missing event-2 continuation edge re-entry bounce, with watch/probation entries labelled low confidence and frozen bundles that are never overwritten. v1: 2 validated, 8 watch; replay statistics only, live-tick edge unproven. Existing v4 `full` packages now include event-2 continuation in candidate generation and were not retrained for it |
| 2026-12-16 | Added runtime matcher (`playbook_matcher.py`) with hash-verified bundle loading, separate `config/playbooks/matcher-policy.json`, context-card flattening, setup/trigger/invalidation/risk decision blocks, derived discretionary features (trend/range, always-in, countertrend, tide/wave/ripple, invalidation clarity), middle-of-range/news/disagreement vetoes, watch shadow-only policy, and `tools playbook match|evaluate-matcher` | Owner requested the matcher be built on the manual scorecard with discretionary frameworks; matcher policy stays separate from the frozen scorecard/playbook so tuning never edits them; model/manual disagreement is logged/flagged and does not auto-trade by default |
| 2026-12-16 | Added shared `engines/risk/engine.py` and dynamic stake: fixed/martingale/dynamic are mutually exclusive, base stake is the floor, dynamic stake combines probability-band cap with matcher conviction `base * (1 + (band_cap - 1) * conviction)`, explicit settings cap fields, journaled `risk_decision` on order intents and trades, paper/Blitz/runner wiring, and fixed-vs-dynamic sizing simulation in matcher evaluation; settings/policy/bundle snapshotted static per run | Owner requested dynamic stake directly proportional to matcher decisions and weighting, base stake as minimum like martingale level 1, mutually exclusive stake modes, and no mid-run settings/calibration changes; dynamic remains disabled by default until replay/shadow evidence proves calibration and risk-adjusted benefit |
| 2026-12-16 | Added signal-only execution policy (`execution.signal_only`, `runner.py paper --signal-only`, `SignalOnlyExecution`) for manual and trained engines; append-only decision journal (`engines/storage/decisions.py`, `decision_root`), canonical reason codes (`engines/events/reason_codes.py`), shared candidate competition with 2-point clear-winner gap and `signal_conflict`/`no_clear_signal`, preloaded manual profile registry/router (`config/manual_profiles.json`, `manual_profiles.py`), and operator tools `manual journal|compare|replay|backtest|dataset`; `eval_trade` now renders manual decisions and generic model receipts | Owner requested signal-only instead of semi-auto, removed tournament mode in favor of merged candidate competition/signal conflict, wanted automatic manual-mode profile switching without violating static runtime, decision journal/reason codes, replay/backtest, learning-loop tooling, and v5 build context docs |
| 2026-12-16 | Added v5 build context docs: `23_MANUAL_MODE_AND_DECISION_JOURNAL.md`, `data/12_MANUAL_LABELS_AND_DECISION_JOURNAL.md`, `24_V5_MODEL_BUILD_PLAYBOOK.md` covering manual workflows, decision/label contracts, learning-loop experiments, and the next-run feature-selection → training → package → paper/live checklist | Owner asked for documentation usable in the next run to build v5 packaged trained signal models |
| 2026-12-16 | Coexistence review fixes: playbook `shadow` keeps legacy model-probability ranking and never blocks orders (only `enforce` uses scorecard ranking/conflict gates); manual mode now applies shared cooldown/open-trade/re-entry/context gates; legacy v4 trained packages keep the six-family universe (`event2_continuation` metadata opt-in) while manual weights cover event-2 continuation; `tick_walk` flat walks are neutral; decision journal rows/labels carry ledger `candidate_id`; replay uses the standard journal schema under `data/decisions/replay` and analytics merge it; playbook validation/evaluate-matcher apply same-tick conflict/dedupe and 60s cooldown; dynamic stake requires enabled playbook at validation, caps at balance, and signal-only tracks hypothetical 60s settlements; `settings.manual.json` added; new frozen manifests use relative paths | Review found shadow-order changes, manual gate bypass, candidate-family drift, orphaned replay journal, double-counted validation stats, and risk cap gaps |
| 2026-12-16 | Account-based settings schema 5: `lanes` (global assets with tick sizes/schedules), inline `signal_sets` (trained packages, manual pointer, rule), `accounts` (demo/live1 with pinned balance id, bridge port, signal set, stake/mode/caps, per-account journal/day ledger). `settings.json` is the single tracked document; balance ids committed by owner decision. Runner command is the account name; `--paper` and `--signal-only` are mutually exclusive parameters, normal trading is the default; confirmation gates (`--i-understand-live`) removed. `--settings` removed; `--test` selects gitignored full-copy `settings.test.json` on runner commands. | Owner asked for unified account environments (`runner.py demo`, `live1`), per-account engines/risk, shared lanes, hard cut from old settings files; details finalized through question rounds |
| 2026-12-16 | Manual configuration moved to `config/manual/`: `profiles.json` (`auto_route: true`, 300s hysteresis, scoring pointer), shared `scoring.json` weights/caps/floors, three full profile overlay files (gate + cooldown 60/45/75s); old `config/event_driven.*` files deleted. Router switches gate/cooldown by 1h structure as before. | Owner kept the router and auto-route on, wanted profiles in one directory with shared scoring |
| 2026-12-16 | Probability bands centralized in `config/playbooks/matcher-policy.json`: `below_breakeven` (deny, cap 1.0), `edge_low` (allow_fixed, cap 1.0), `edge_moderate` (allow, cap 1.5), `edge_high` (allow, cap 2.0). Manual mode hard-gated by band admission: below breakeven or unknown probability denies; manual probability is fitted calibration curve else matcher probability estimate, so manual accounts require playbook enabled. Journal `probability_band` replaces the 5-point bucket; `edge_low` dynamic amplification disabled. | Owner asked for a streamlined centralized admission plan; keeps fixed stake as the floor and avoids amplifying marginal edges |
| 2026-12-16 | Live promotion: gold, SPX, oil, DXY v4 packages promoted to `promotion_scope: live` manifests (`v4-live.json`) by owner authorization for the five-lane `live1` account; synthetic holdout evidence only, no live-tick edge for those four. `live1` runs fixed $1 stake, martingale disabled, `max_open_trades=5` (one per asset). | Owner chose five lanes on live1, five concurrent positions, fixed stake, and promoting all four packages; recorded as owner-authorized policy change, not evidence |
| 2026-12-16 | Per-account order journals/day ledgers and global+optional account kill switch; market data (ticks/candidates/decisions) shared. Tools take positional account; offline tools need no account. Signal-only execution tracks hypothetical 60s settlements so risk state advances. | Owner wanted shared market records but not merged broker order journals/ledgers; unified CLI and test sandbox |
| 2026-12-16 | Gold manual profiles are now full data-fitted trading configurations: `engines/signal/event_driven/features.py` optionally copies `control_z_1h`/`spell_minutes` from the hour auction (feature schema 6.1.0); `decision.py` adds direction-aware walk evidence `walk_alignment`/`walk_persistence`/`walk_footprint` through a shared `compute_evidence` used by runtime and offline fitting; `EventDrivenCalibration` owns `allowed_families`, per-profile `probability_bands`, `band_derivation`, and `fit_metadata`; `TriggerEngine` supplies causal 180s walk evidence, snapshots active-profile bands (and overrides matcher sizing bands), and enforces `allowed_families`. `tools manual fit-profiles` fits caps/weights/curve on discovery only, derives bands from discovery Wilson lower bounds at payout 0.86, searches gate/cooldown on discovery, and writes configs/reports; `tools manual offline-backtest` replays saved profiles split-by-split. Gold results: discovery AUC 0.522, holdout AUC 0.498, live AUC 0.504; fitted bands are `below_breakeven` deny, `edge_low` 0.537634 fixed-only, `edge_moderate`/`edge_high` unavailable at 1.0/cap 1.0 because no discovery bin cleared break-even; all three profiles are experimental (balanced holdout 41.43% on 70 trades; trend_continuation 42.03% on 69; range_rotation 25% on 4, live 0), so no profile meets strict promotion and no demo orders were placed. `tools playbook scan` resolves lane pip/tick sizes from settings lanes (scoring.json no longer carries them) and gold parquet was rescanned. `settings.test.json` is now gold-only with demo `signal_set: manual`; `runner.py check demo --test` passes. | Owner requested data-backed manual profiles, data-derived probability bands, walk evidence in the fitted score, per-profile bands, strict CI promotion, and offline-then-demo rollout; the honest data result is an unproven edge and zero promoted profiles, so demo execution stays gated |
| 2026-12-16 | Removed manual profile switching completely and pinned one static profile per asset like trained packages: deleted `ManualProfileRouter`, auto-route/hysteresis, registry `config/manual/profiles.json`, and the `balanced`/`trend_continuation`/`range_rotation` runtime files; `signal_sets.manual.profiles.<symbol> -> config/manual/XAUUSD_op/balanced.json` resolves once at startup; `ManualSettings` and `settings.manual` removed; `TriggerEngine` keeps static profile metadata/calibration/bands for the whole run. Added `engines/risk/condition.py` + profile `condition_risk`: static `allow`/`cautious`/`wait` policies over hierarchical causal condition keys (`volatility.state`, `+auction_state.label`, `+walk_relation`), cautious floors/fixed-only/no martingale/cooldown extension, wait blocking + hypothetical 60s shadow outcomes, realized condition drawdown/losing-streak breach to wait, and shadow posterior-confidence recovery. Journals record `condition`. Rebuilt gold profile from discovery only: one all-family `balanced` profile; condition actions 50 wait / 5 cautious / 0 allow; discovery 2 trades, holdout 0, live 0; strict promotion fails (experimental); no demo orders. | Owner rejected mid-run profile switching: runs must have one static configuration equal to startup, like a trained package; profile should cover all tradeable conditions and encode condition-specific risk/caution/wait behavior rather than switch profiles; data shows no favorable gold condition under discovery evidence |
| 2026-12-16 | Added trained-mode risk guardrails via shared `ConditionRiskController` and pinned per-asset trained risk profiles (`signal_sets.trained_v4`/`trained_v4_live.risk_profiles.<symbol> -> config/risk/{asset}/risk-v1.json`, required for every event-driven trained lane and hashed/validated at startup). `SignalSettings.risk_profile_path` + calibration resolution attach `condition_risk`; package trigger applies condition `allow`/`cautious`/`wait` with probability/expected-value floors, cautious fixed-only/no martingale/dynamic amplification, extended cooldown, shadow tracking, settlement state updates, condition journal fields; legacy non-package trained inference fails closed when a risk profile is present. `RiskEngine` condition wait/cautious handling now covers trained signals. Added `tools manual fit-trained-risk` (all-candidate discovery derivation) and 5 pinned profiles (US2000_N 65/3/5, XAUUSD_op 50/5/0, USSPX500_N 58/3/4, USOUSD_op 51/3/1, DXY 78/3/0 wait/cautious/allow); v5 promotion should refine profiles with package out-of-sample decisions. v4 package contracts and manual/trained coexistence preserved. | Owner requested trained mode have risk exposure guardrails and remain compatible with manual mode in the same event-driven engine; shared controller/risk profiles keep static per-run behavior and no hidden account loss cap |
| 2026-12-16 | Searched three tiered all-family gold manual profiles (`conservative`, `balanced`, `aggressive`) with fixed $1 stake and one open position. Added `tools/manual/search.py` and `tools manual search-profiles` searching four fitted model variants (caps quantile/L2/pooled), condition action thresholds, probability floors 0.46–0.53, four gates, cooldowns 45/60/75, and nine condition-risk budgets on discovery only; holdout Dec 11 and live Dec 14–15 evaluated after selection. Generated `config/manual/XAUUSD_op/{conservative,balanced,aggressive}.json`, deleted old `gold-v1.json`, pinned `balanced.json` in settings. Holdout: conservative 24.9/h, 54.4% win, EV +0.0127, DD -$21.88, streak 6; balanced 26.6/h, 53.7%, EV -0.0007, DD -$30.58, streak 9; aggressive 32.4/h, 49.9%, EV -0.0726, DD -$71.92, streak 9. Live validation small and negative for conservative/balanced; owner manually promotes. | Owner requested finding 3 good manual profiles for gold from data with good win rate, low drawdown/streak, ≥12 trades/hour, fixed $1, all-family static profiles, condition policy searched, and files at `config/manual/XAUUSD_op/{profile}.json` |

| 2026-12-17 | Calibration audit repair: per-fold family-offset refit found unstable (DXY/US2000 single-day high-tail OOF rows with realized win rates 39.35%/51.45%, final tables below break-even). Reset calibration to `family_offset_mode: zero_baseline`, added `calibration_audit` requiring final table clears break-even + OOF high-tail ≥30 decided rows across ≥2 days + realized OOF win rate ≥ break-even + stable offsets; search/preflight gate on audit. Re-ran preflight: all five NOT READY; DXY 62 single-day high-tail rows realized 32.3%, final max ~0.513; other four zero high rows, final max ~0.499–0.511. No profiles written; settings untouched. | Owner said process seemed flawed; audit confirmed predicted OOF probabilities were being mistaken for realized edge and per-fold offsets were unstable |
| 2026-12-17 | Pre-five-asset manual search hardening: per-asset `config/manual/{asset}/search-policy.json` for all five assets with actual split dates; schedule-aware active hours from source synthetic tick corpus for discovery/holdout and live tick store for live validation (scheduled-open UTC hour with at least one tick); shared pure scoring/band/veto/cooldown/cautious-condition core (`manual_decision.py`, `condition.py`) used by runtime and `simulate_v2`; added `check-search` preflight and parity/coverage tests; per-asset search/validation reports and profile-only writes; fixed canonical break-even ladder. Preflight all five READY; DXY/US2000_N have discovery OOF rows above break-even (465/839), XAUUSD_op/USSPX500_N/USOUSD_op zero; no five-asset search run yet. | Owner chose all five assets, per-asset policies, schedule-aware active-hour coverage (source ticks for discovery/holdout, tick store for live), fixed canonical ladder, shared tier rules, shared pure core, and profile writes only without editing settings |
| 2026-12-17 | Revised neutral v2 scorecard from discovery-only feature audits: replaced the six-axis near-chance hand scorecard with a five-axis integer scorecard (`context` 3, `trigger` 1, `structure` 2, `volatility_session` 1, `path_180s` 8; max 15) using the validated positive signals (probe auction state, low acceptance time, failed-breakout/mixed structure, non-expanding volatility, adverse pre-trigger path/walk). Restored family offsets as stability-gated (`family_offset_mode: stable`: same nonzero value in >=3 day-blocked folds, support >=3 discovery days, >=0.002 Brier gain; unstable forced 0). Removed legacy offline manual fit/backtest commands (`fit-profiles`, `offline-backtest`, `fit-trained-risk`), `tools/manual/offline.py`, and `config/manual/scoring.json`; calibration fixture moved to `tests/fixtures/legacy_calibration.json`; `tools playbook scan` requires lane tick sizes from `settings.json`. | Discovery feature audit showed meaningful predictive signal (HGB OOF AUC ~0.56, path/walk components strongest) while the old hand scorecard was near chance; unstable offsets were a selection problem, not a reason to abandon offsets permanently; legacy fit/weights-curve paths were dead and misleading |
| 2026-12-17 | Ran discovery-only search and one-shot read-only validation for all five assets after the revised scorecard and stable-offset calibration. Preflight all five READY (final table max: XAU 0.560812, US2000 0.690511, USSPX 0.620693, USOUSD 0.648144, DXY 0.570879; stable offsets: only XAU `pb-e2-continuation-edge-reentry-bounce:-3`, all others zero). Search wrote profiles only: XAU/USSPX/USOUSD `aggressive`+`balanced`, US2000 `aggressive`, conservative none, DXY none (no discovery candidate met hard constraints). Validation holdout: XAU 63.5% win/337 decided, US2000 56.9%/348, USSPX 52.5%/339 (aggressive) and 51.6%/304 (balanced), USOUSD 54.1%/146; live report-only samples tiny (2-49 decided). No profile pinned; no settings edit. | Synthetic holdout/live pre-screen only; DXY honest no-profile result; aggressive/balanced duplicates may occur; no demonstrated live edge |
| 2026-12-17 | Account re-layout + all-manual live setup: renamed accounts to `live` (REAL ACCOUNT, balance `12633665`, port 8766, fixed $1 max 1), `tournament1` (old live1 / New Year Global Tournament, balance `1178575504`, port 8767, fixed $1 max 2), `tournament2` (TOURNAMENT IQ LAUNCH, balance `1178610277`, port 8768, dynamic base $5 max multiplier 2.0 / max stake $10, max 4), `tournament3` (TOURNAMENT WEEKEND TREAT, balance `1178610290`, port 8769, fixed $1 max 4), `demo` (PRACTICE ACCOUNT, balance `108121381`, port 8777, fixed $1 max 4). Removed DXY from active lanes; added `signal_sets.manual` with aggressive profiles for XAUUSD_op/US2000_N/USSPX500_N/USOUSD_op; all accounts `signal_set: manual`, playbook `shadow`; updated both settings.json and settings.test.json; renamed old live1 data/trade logs to tournament1-*; started `runner.py tournament2` (live, 4 lanes, warming up). Balances verified through the Chrome extension bridge on port 8768: live $5.72, tournament1 $2.26, tournament2 $100, tournament3 $100, demo $100. | Owner-confirmed account renames/ports/stakes and all-manual setup; live persists in shadow mode without playbook enforcement; `live` still lacks the planned max-2-consecutive-loss guard. |
| 2026-12-17 | Operational hardening after ghost runner incident: stopped orphan `runner.py tournament2` PID 31804/23260 (port 8768) safely after confirming flat/settled; added immediate `PortInUse` detection (`ensure_port_available`, `IQClient.connect` races server task) and `ExtensionBridge` client close cleanup; added runner lifecycle registry `data/trade/active-runners/<port>.json`, stop markers `data/trade/STOP` and `data/trade/{account}.stop`, heartbeat stop-marker/extension `IQ_CONTROL stop` consumption, final stopped heartbeat publishing, `tools runner status|stop`, and `tools/trade` connect-in-finally cleanup; extension v1.8 popup shows runner identity/heartbeat state/bridge errors and adds Stop runner button. Added `tests/test_runner_hardening.py`. | Previous background runner survived its terminal and caused misleading 60s "extension did not connect" errors; hardening makes duplicate ports fail fast, enables graceful shutdown without terminal/Ctrl+C, and exposes active process identity in the extension. |

| 2026-12-17 | Added US30_N (active_id 1472, broker US30:N) and US100_N (active_id 1471, alias of broker USNDAQ100:N) as `collect_only` lanes with the US2000 schedule; ticks write to `data/ticks/{asset}` with `provenance=live` without orders/profiles. Added collect-only lane validation/runner collector workers and extension v1.9+ popup Data collection card. Added single-writer collection lease (`data/trade/collector.lock`) so shared ticks write from one active account runner while others standby/take over. Added live-tick-store warm-start for trading lanes (recent 8 contiguous completed live candles; skip warm-up when valid, fallback to broker seed/live warm-up) and registry alias handling for US100_N. Updated `settings.json`/`settings.test.json`; existing accounts/manual profiles unchanged. | Owner requested US30/US100 data collection, skip warm-up when recent data exists, always collect as much as possible, shared collection across accounts, and extension visibility of collection status; no manual profile/search changes. |
| 2026-12-17 | Added `DXY` (active_id `2325`, broker `DXY`) as a `collect_only` lane with the `US2000_N` schedule in `settings.json` and `settings.test.json`; live ticks write to `data/ticks/DXY` with no profile, signal runtime, or orders. | Owner requested DXY live data collection without trading it. |
| 2026-12-17 | Extension v1.10: `background.js` now reloads all matching IQ Option tabs on `runtime.onInstalled` so reloading/updating the unpacked extension refreshes stale content scripts immediately; manifest bumped to `1.10`. | Runner failed with `extension did not connect` after extension reload because open IQ Option tabs still held content scripts from the previous extension instance. |
| 2026-12-17 | Fixed draw settlement detection: `iqoption_api/client.py` `_is_settlement` now normalizes the result and accepts draw/tie aliases (`draw`, `equal`, `tie`) plus loss aliases (`loose`, `lose`, `lost`), and `Settlement` normalizes `win`/loss properties. Previously a broker tie at expiry was ignored until `settlement_timeout_seconds`, marking the trade `unresolved_broker` and halting the shared guard. Added regression tests for draw recognition and non-halting draw settlement. | Live option `14549506889` expired exactly at its entry price and triggered a false `settlement_timeout` halt. |
| 2026-12-17 | Account-level martingale: added `martingale.scope: "lane"|"account"` (default `lane`), shared account state key `{mode}:{account}:ACCOUNT`, and one shared `MartingaleStakePolicy` across all lane execution engines in a run. Configured `tournament2` with `stake=3`, `stake_mode=martingale`, ladder `$3/$7/$15/$33` (4 levels, 86% floor, full exposure `$58`), `on_bust=reset`, `scope=account`; disabled dynamic stake (mutually exclusive). Added CLI `--scope`, tests for shared multi-lane paper/RiskEngine sequences and CLI/state key behavior. | Owner requested testing an account-level martingale on tournament2 with base $3 and max level 4, tracking all trades across the account. |
| 2026-12-17 | Dropped `USSPX500_N` from `lanes` and `signal_sets.manual.profiles` in `settings.json` and `settings.test.json`; trading lanes are now `US2000_N`, `XAUUSD_op`, and `USOUSD_op` (plus collect-only `US30_N`, `US100_N`, `DXY`). Historical profile/history/model files retained. | Owner requested dropping US 500 so `tournament2` trades only gold, crude oil, and US 2000. |
| 2026-12-17 | Duplicate tick-frame ingress guard: `TickFeed._on_frame` now drops duplicate deliveries of the same broker `candle-generated` frame per asset using the raw broker `at` timestamp (10 s window; full-message hash 1 s fallback when `at` is absent), counts `duplicate`, assigns no sequence, and preserves distinct same-price updates (new `at`). `ExtensionBridge` tracks all clients streaming each `active_id`, warns when >1 client overlaps, and falls back to another connected streaming client on disconnect. Cleaned today's contaminated `data/ticks/{US2000_N,XAUUSD_op,USOUSD_op}/2026-12-17.csv` (backups under `data/backups/tick-dedupe-20261217/`) using paired copies from the 29.3-min run (`09:33–10:02 UTC`), reducing those windows to one tick per second; run reports/orders left as audit records. This supersedes only the same-frame duplicate-delivery part of the 2026-11-21 repeated-events decision; distinct broker updates are still preserved. | Live run `20261217T093308922129Z-live-US2000_N` placed only 2 trades because two/three tabs streamed the same assets and duplicated every tick (~120/min/lane vs ~60); duplicated ticks zeroed `path_last_tick_impulse_atr3` (400/404 candidates) and collapsed score totals. Owner plans 17 assets across multiple tabs and requested ingress never let duplicates affect the bot again. |
| 2026-12-17 | 17-lane portfolio + bridge daemon + daemon-hosted account coordinator: catalog 17 lanes (10 non-OTC, 7 OTC; 14 new `collect_only: true`; only `US2000_N`/`XAUUSD_op`/`USOUSD_op` trading with pinned profiles); dropped `US30_N`/`US100_N`/`DXY` from active lanes (archives kept); static `config/lane_sets/{non_otc,otc}.json`; max 10 lanes per runner with `--lane-set` / `--lanes` / `--lane` selection and provenance; `tournament2.max_open_trades=3` with effective cap clamped to selected trading lanes (all-collect-only = 0); per-account `bridge_daemon.py` auto-started by first runner/tool and stopped only by `tools bridge stop`; daemon owns extension WebSocket, `active_id` subscription fanout, frame memory, command routing, duplicate guard, and canonical per-asset tick collection with `data/trade/asset-collectors/` leases for all configured catalog assets; runner/tool clients (`IQ_RUNNER` hello) preserve `IQClient`/`TickFeed` interface; `AccountCoordinator` in daemon owns shared open/pending slots/max-open, per-asset lock, account/lane martingale ladder loaded from existing `martingale-state.json`, guard halt/kill-switch propagation, serialized order journal, and atomic live day ledger; multi-run registry `data/trade/active-runners/<port>/<run>.json`, `tools runner stop <account>` stops all account runners, extension popup aggregates `runner_runs`/daemon collection/halt, `IQ_CONTROL stop` broadcasts all runners; migrated `tools trade`, `tools history_data harvest`, `runner.py asset-discover` to daemon clients; added `tools bridge status|start|stop` and tests. | Owner requested full 17-asset two-tabs/two-runners tournament2 portfolio, auto-started persistent daemon, daemon-hosted account coordinator, per-asset canonical collection leases, and multi-run observability in one pass. |

| 2026-12-17 | Account-scope martingale concurrency fix after live run 20261217T122428790743Z-live-US2000_N: coordinator quote/admit is authoritative; first flat-account normal trade is the single ladder anchor; while anchor open concurrent trades (cautious or normal) are base-stake level-1 one-offs that never mutate the ladder; cautious condition always fixed base non-ladder one-off (fixes daemon path applying cautious win to account ladder); `martingale.max_concurrent_trades` default 3 (effective min account max_open_trades, account scope only); anchor cancel releases anchor; lane-scope keeps independent per-asset ladders with same cautious non-ladder and one-off ignored settlement (account concurrency rules account-only); startup and graceful runner shutdown reset both account and lane ladder state to level 1 (never resume persisted rung); added `data/trade/{account}-martingale.jsonl` audit events and journal fields; `engine` quote overrides stale local stake; `tools martingale set --max-concurrent-trades`; tests added. | Owner observed `$3` cautious then `$15` from carried level 3 concurrent in live run; chose Option A concurrent one-offs at level 1 with cautious unchanged as non-ladder one-off, reset both scopes on startup/graceful shutdown, policy cap default 3. |

| 2026-12-17 | Extension v1.11: daemon-only heartbeat (`daemon_only: true` with `daemon_collection`) now keeps the popup Data collection card live while no runner is active; background stores daemon state separately from runner heartbeat; popup renders daemon collection/status independently (`runner idle, collection continues`), while runner card/offline state remains driven by runner heartbeats. JS syntax checked. | Owner noted collecting card disappeared/went empty when runner stopped even though daemon kept collecting; split daemon collection state from runner state. |

| 2026-12-17 | `tools history_data harvest` backfill hardening: per-process request id ranges (concurrent harvests cannot collide), `--symbol` registry fallback naming when a daemon capture lacks its one-time catalogue frame, symbol-scoped writes when `--symbol` is given, and `--anchor-session` to seed `--backfill` from an earlier capture when tabs are not currently streaming. Collected 5s candles for the 10 non-OTC lanes into `data/history/assets/` (broker 5s retention now starts 2026-12-10 for the seven new lanes; existing US2000_N/XAUUSD_op/USOUSD_op history retains 2026-12-09). | Owner requested Dec 9–16 5s candles for the 10 non-OTC tabs for the next tuning round; fixed backfill naming and anchor gaps found during collection. |

### Known Limitations

- History is **bars, not ticks**: no tick density, no real POC, no volume (`volume` is `0` on every frame).
- Training features from history are structure-only; 5s close rows are `broker_5s`, derived 60s ticks are `candle_derived`, and neither is an observation.
- Scrollback depth is whatever the platform serves; the report shows the oldest bar reached.
- Demo and live execution exist: a signal can place one Blitz order and settle from the broker. Live accounts pin `accounts.<name>.balance_id`; the owner chose no loss cap, so the persistent per-account day ledger is the only daily record.
- Current catalog has 17 lanes: three trading (`US2000_N`, `XAUUSD_op`, `USOUSD_op` with pinned aggressive manual profiles) and 14 `collect_only` lanes (10 non-OTC + 7 OTC). Committed accounts all use `signal_set: manual`; `tournament2` runs account-scope martingale $3/$7/$15/$33 (max 4) with configured max_open 3; `live` fixed $1 max 1; `tournament1` fixed $1 max 2; `tournament3`/`demo` fixed $1 max 4. `US30_N`, `US100_N`, and `DXY` were dropped from active lanes; archives remain. Multiple runners on one account/port (two lane sets/two tabs) and daemon-coordinated execution are implemented and unit/integration tested but not yet observed in a live production session.
- Accounts are declared in the tracked `settings.json` (real balance ids committed by owner decision: demo `108121381`, live `12633665`, tournament1 `1178575504`, tournament2 `1178610277`, tournament3 `1178610290`); `settings.test.json` is a local gitignored full copy; no `--settings` override exists. Bare `runner.py` only lists accounts.
- Manual mode is hard-gated by the canonical v2 8-band table (`below_breakeven`/unknown deny, `edge_low_1..3` fixed only, graduated dynamic caps 1.25/1.5/1.75/2.0). `playbook.version` must be `v2`; runtime rejects v1 bundles. Manual probability comes from the pinned profile's asset-specific `calibration` block (day-blocked OOF Beta-Binomial/PAVA score table plus stability-gated family offsets). All five committed accounts use `signal_set: manual` with pinned aggressive profiles for the three trading lanes; `playbook.enabled` is true with `mode: shadow`. The 14 collect-only lanes need no profile.
- The pre-v2 gold manual profiles under `config/manual/XAUUSD_op/` and the legacy `config/manual/scoring.json` fit config were deleted. Per-asset v2 search policies live at `config/manual/{asset}/search-policy.json` for all five assets. The v2 search (`tools/manual/search.py`, `tools/manual/v2_profiles.py`, `tools/manual/validation.py`, preflight `tools manual check-search`) uses discovery-only day-blocked OOF selection with tier constraints: conservative 10-15/h DD $12 streak 5, balanced 12-18/h DD $22 streak 7, aggressive 12-24/h DD $35 streak 9; min 300 OOF decided trades, holdout min 220/260/300, live report-only warning <30. Active hours are schedule-aware: discovery/holdout from the source synthetic tick corpus and live validation from the asset tick store; only scheduled-open UTC hours with at least one tick count. The revised neutral five-axis scorecard (max 15) replaced the old scorecard after discovery-only feature audits showed the old hand scorecard near chance; stable family offsets (`family_offset_mode: stable`, >=3 folds same sign/value, >=3 days support, >=0.002 Brier gain) replaced the unstable per-fold offset refit and the temporary zero-offset baseline. Preflight passes for all five assets; discovery search wrote `aggressive` for XAUUSD_op/US2000_N/USSPX500_N/USOUSD_op, `balanced` for XAUUSD_op/USSPX500_N/USOUSD_op, no conservative tier, and no DXY tier (search wrote profile files only and never edited `settings.json`). Read-only validation: XAUUSD_op holdout 63.5% win on 337 decided (aggressive/balanced), live 25.0% on 8; US2000_N aggressive holdout 56.9% on 348, live 34.7% on 49; USSPX500_N holdout 52.5% on 339 (aggressive) / 51.6% on 304 (balanced), live 57.1% on 7; USOUSD_op holdout 54.1% on 146, live 33.3% on 3; DXY no profiles. Synthetic holdout and tiny live-tick validation are pre-screen only; no live edge is demonstrated.
- Runtime and offline profile simulation share pure scoring/band/veto/cooldown and cautious-condition helpers (`engines/signal/event_driven/manual_decision.py`, `engines/risk/condition.py`); parity tests cover scoring/band, playbook selection, cautious failures, and open-trade/cooldown sequencing. Active-hour coverage is recorded in preflight/search/validation reports with missing files/dates and excluded closed hours.
- The neutral shared v2 bundle (`config/playbooks/v2/`) contains no asset-fitted probability table, score offsets, or evidence; `config/playbooks/v2/manifest.json` hashes reflect the neutral rebuild. Global fallback bands deny gold candidates below break-even. Existing trained risk profiles (`config/risk/{asset}/risk-v1.json`) are untouched and use the global v2 8-band fallback. New trained risk profiles may pin their own canonical 8-band table. Trained regression package probability remains canonical for trained admission.
- 8-band schema validation is hard cut: exactly eight canonical ids, fixed admission/cap schedule, strictly increasing thresholds starting at 0.0. The old four-band table is rejected by `load_risk_profile`/v2 validators; legacy manual profile files load only for non-band fields and their old band table is ignored. No backward compatibility is provided for v1 bundles or 4-band profiles.
- Trained mode and manual mode share `ConditionRiskController` (candidate condition gating, shadow outcomes, settlement state, cautious fixed-only, wait blocking). Only one static profile/risk profile is resolved per lane at startup; no switching exists.
- Legacy offline manual fit commands (`fit-profiles`, `offline-backtest`, `fit-trained-risk`) and `tools/manual/offline.py` were removed; the legacy calibration file needed by loader tests moved to `tests/fixtures/legacy_calibration.json`. `tools playbook scan` now requires lane pip/tick sizes from `settings.json` rather than loading `scoring.json`.
- Feasible v2 profiles are discovery-search outputs; all committed accounts now pin the three aggressive profiles (`XAUUSD_op`, `US2000_N`, `USOUSD_op`). `tools manual check-search` is the read-only preflight, `search-profiles` writes feasible profiles only, and `validate-profiles` reports holdout/live once without mutating profiles. The `settings.test.json` local sandbox is not production evidence.
- Manual mode is **static per run**: one pinned full profile per asset, resolved at startup, with no registry/router/auto-route/hysteresis and no mid-run profile switching. `condition_risk` may change runtime risk state (`allow`/`cautious`/`wait`, condition drawdown/streak breach, shadow recovery) but never swaps profile, calibration, or wiring. The manual signal set is pinned in `settings.json` and `settings.test.json`.
- The live `positions` reply has not been captured with an open entry; adoption depends on `external_id` or the nested raw event and halts if it cannot resolve one.
- Awaiting `buy` pauses that lane's tick loop for roughly the confirmation latency; the other lanes keep running, and the gap is logged but not compensated.
- Blitz has a 30-second expiry floor; a one-second contract is not offered by this broker.
- A dataset, training, and evaluation pipeline exists (`tools signal dataset|train|evaluate`), but no IQ-trained artifact has been validated on held-out live ticks.
- No introduced-model edge on real data has been demonstrated. The shipped cycle package is a wiring and gate check, not evidence.
- Gold v4 is trained on synthetic ticks derived from Dec 7–11 gold 5s candles; its only live holdout is 38 minutes on Dec 14 (4 placed trades), so its synthetic holdout edge is not yet a live-tick edge.
- The cycle rule report is a baseline with bar-close settlement; it is not a tick-path backtest and not evidence of an edge.
- A lane idles when no open tab streams its asset; multiple open tabs on the same account/profile may stream overlapping assets and their duplicate broker frames are deduplicated at tick ingress.
- A lane that cannot be quoted refuses the whole run (`start()` fails closed), so a demo or live start needs every lane tradable at that moment. Outside an instrument's session, remove the lane from `settings.lanes` or swap it for its `-OTC` twin (and update every signal set/account lane references).
- `-op` and `:N` instruments stream only during exchange hours; the `-OTC` twins are a settings edit away but need their own tick sizes.
- Tick sizes were measured from each asset's own live tick store; a new asset still needs its own measurement before its lane can start.
- Five simultaneous positions on one balance has never been observed, so the account-level exposure path is unproven in production.
- The manual signal set is pinned to the four active-lane aggressive profiles on all five committed accounts; portfolio risk and live execution across four simultaneous lanes remain unproven in production.
- **v4 trained route is legacy for the next phase.** Existing v4 packages remain for the committed accounts only; do not train/promote new v4 artifacts or use v4 trained mode as the first validation of rebuilt features. Build v5 packages next (see `docs/system/24_V5_MODEL_BUILD_PLAYBOOK.md` and `docs/planning/v5-next-run-context.md`).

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
- Treating `runner.py <account>` as a paper command or expecting a live confirmation flag; normal account commands trade and `--paper`/`--signal-only` are explicit mutually exclusive modifiers.
- Adding or relying on `--settings`, `settings.live.json`, `settings.demo.json`, `settings.manual.json`, or schema 3/4 documents; schema 5 is the only accepted form.
- Letting manual candidates bypass the matcher probability-band admission gate or treating unknown probability as allowed.
- Merging demo/live broker order journals or day ledgers across accounts (market ticks/decisions stay shared).
- Editing `settings.test.json` into the repo or using it for production records; it is a local gitignored sandbox copy.

- Describing IQ Option Bot as Pocket Auto v3, or `engines/` as "the vendored engine".
- Importing or transferring Pocket-trained artifacts.
- Training on broker candles when tick-profile features are used at inference.
- Adding a second socket or port inside one account/profile; one bridge port per account/Chrome profile, and one process per port.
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
- Martingale or loss-doubling without an explicit validated ladder, payout floor, `max_level`, and `on_bust` limit.
- Enabling dynamic stake before matcher calibration/shadow review or without explicit caps; combining it with martingale; or changing settings/matcher/scorecard mid-run.
- Treating a watch playbook, matcher shadow decision, or model/manual disagreement flag as permission to trade.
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
19. **Never call derived ticks observations.** `candle_derived` rows use `ohlc4-v1`; 5s close observations carry `provenance=broker_5s` and `close-5s-v1`. Neither is a tick print.
20. **Capture through `tools history_data harvest`.** Do not add a second capture path or bind the bridge twice.
21. **Every wire-protocol claim cites a fixture hash.** No guessed frame names.
22. **Journal the order intent before sending.** Never retry a `buy` frame.
23. **Keep fixed stake as the default.** One open trade; martingale is opt-in (`accounts.<name>.martingale.enabled`), must use an explicit validated 86%-floor ladder with `max_level` and `on_bust`, and keeps persisted state scoped by `scope: lane|account` (`account` shares one loss streak across all lanes). No hidden loss-doubling.
24. **Wait for live warmup.** Do not replay historical ticks to fake readiness.
25. **Keep `broker_seed` and `candle_derived` distinct** in every dataset and artifact.
26. **Pin the feature schema in every model manifest.** A schema or engine change invalidates old artifacts.
27. **Blitz only; live accounts are explicit.** The account command is the environment (`live`, `tournament1`, `tournament2`, `tournament3`, `demo`); live accounts pin `accounts.<name>.balance_id`, require no confirmation flag by owner decision, and have no validated edge or loss cap. Never weaken the pinned balance/kill-switch/scope checks.
28. **Schema 5 accounts and signal sets are the only configuration.** One tracked `settings.json`; `settings.test.json` is a local gitignored sandbox selected by runner `--test`; tools take the account positionally where account state is needed. Never add a second settings file or `--settings` flag.
29. **Manual admission uses the canonical v2 8-band table.** `below_breakeven`/unknown deny, `edge_low_1..3` are fixed stake only, `edge_moderate_*`/`edge_high_*` allow dynamic caps 1.25/1.5/1.75/2.0; never lower thresholds below break-even or until trades appear and never let manual candidates skip the band gate. Probability comes from the pinned profile's `calibration` block (asset-specific day-blocked OOF table + family offsets); probability thresholds are canonical 8-band and score cutoffs are derived/displayed.
30. **v2 is a hard cut.** `playbook.version` must be `v2`; runtime rejects v1 bundles and non-v2 band tables. The shared bundle is neutral (no `probabilities_by_total`, no `score_offset`, no evidence); do not add backward compatibility for the old four-band vocabulary or restore shared asset calibration. Existing trained risk profiles use the global v2 8-band fallback; existing pre-v2 gold manual profiles were deleted and must not be recreated outside a feasible v2 search.
31. **Order records are per account; market records are shared.** Never merge demo/live order journals or day ledgers; keep ticks/candidates/decisions shared by asset.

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
| 2026-12-14 | Multi-asset lanes: settings schema 4 (`assets[]`), per-lane calibration views, bridge client ids with `active_id` command routing, shared `Portfolio` guard and account/per-asset caps, per-lane tick stores and counters, `by_asset` report and ledger sections, five configured lanes | Implementation agent |
| 2026-12-14 | Multi-asset verification on live charts: a quiet lane warns and idles instead of ending the session (the run stops only when every lane is silent), `run.json`/`status.json` keep per-lane provenance through shutdown, paper trade ids carry the lane symbol (five lanes sharing one sequence collapsed trades in the report), measured tick sizes replaced the three provisional values, `--seconds` bounded runs | Implementation agent |
| 2026-12-14 | Graceful shutdown: stop event on SIGINT/SIGTERM, bounded settlement wait, `shutdown_reason`, final `status.json`, `summary.json`, report paths and metrics printed; feed watchdog (`feed_stalled`) and tick-independent settlement drain | Implementation agent |
| 2026-12-14 | Event engine v1 on US 2000: removed hour features/proxies, close-5s decision grid, candidate-level directional win model, calibrated filter with EV threshold and cooldown, placement-aware evaluation, live rejection/pipeline telemetry | Implementation agent |
| 2026-12-14 | Rolled back the 5s decision cadence to tick-driven; added `tools history_data synthesize-ticks` (candle-formation-scaled synthetic ticks, `synthetic_5s`), built the synthetic tick dataset, trained package v2 on grid `tick`, promoted v2/v2-live | Implementation agent |
| 2026-12-14 | Event engine v3: added candidate policy `edge_rotation` (rotation events 1, 4, 5 only), artifact schema 6, runtime/evaluator policy enforcement, richer backtest payload (shadow, by_event_id, by_hour_bucket, candidate_records), trained and promoted v3/v3-live; wrote backtests under `data/event_datasets/US2000_N/v3_edge_rotation/` | Implementation agent |
| 2026-12-14 | Added named re-entry chains (`reentry.py`: none, chainA..chainG; active `chainG` in both trained calibrations), runtime settlement hook and shadow-confirmation handling, `--reentry-chain` evaluation override, sequence fields in the candidate ledger, and the all-chain backtest grid (`reentry_chain_grid.json`/`.md`) | Implementation agent |
| 2026-12-14 | Added `engines/market/schedule.py` (`TradingSchedule`), asset `schedule` parsing, US 2000 schedule in both settings documents, runner pre-close/closure entry gating, schedule-aware watchdog, live closed-market start refusal, and `runner.py check` schedule status output | Implementation agent |
| 2026-12-14 | Non-stop feed recovery: non-fatal `feed_stalled` wait states, ordered page-reload requests via extension v1.1 background worker and `IQClient.request_page_reload`, deferred payout at closed-market startup, market-state reset on recovery, feed/reload status fields, and recovery tests | Implementation agent |
| 2026-12-14 | Added operator status model (`engines/telemetry/operator.py`), warm-up progress (`DataEngine.progress`, `SignalRuntime.warmup_status`), session statistics, `IQ_SYSTEM_STATUS` bridge push, reload-ack verification, and extension v1.2 visual popup (session/day stats, open trade, feed health, recovery, events, badge) | Implementation agent |
| 2026-12-15 | Extension v1.3: toolbar popup keeps the compact view and adds **Detach**, which opens/focuses a normal Chrome dashboard window (`chrome.windows.create`) whose ID and bounds persist in `chrome.storage.session` | Chrome extension popups are anchored and cannot be dragged to another virtual desktop; a real Chrome window solves that without changing the status feed or trading path |
| 2026-12-15 | Implemented v4 path-feature event stack: `path_features.py` causal 5-tick path layer; filter schema 4.0.0 and directional path schema 7.0.0; logistic-regression directional and filter models; full event policy (events 1–5, both readings); dataset schema 7 with raw path + context; v4/v4-live manifests and config switch; backtest JSON/Markdown under `data/event_datasets/US2000_N/v4_path/` | Replaces the old 3.0.0 filter block and v3 directional block per the operator plan; gives a reproducible holdout (Dec 11 synthetic + live tail) and keeps old v3 artifacts untouched |
| 2026-12-15 | Signal cooldown defaults to 60s and is tunable via lane calibration `signal_cooldown_seconds`; evaluation defaults to the lane config and reran v4 backtests/chain grid with 60s | Config files are now the source of truth for live and backtest placement cooldown; v4 training PnL rose to +$194.00 at $1 and Dec11 holdout to +$30.82 after the 60s setting |
| 2026-12-15 | Prepared live v4 trial: `settings.live.json` stake 1.0 on pinned real account; `config/event_driven.us2000.live.json` uses `v4-live`, `chainF`, signal cooldown 60s; `runner.py check` validates; balance 8.06 USD | Owner requested stake $1 and chainF for the v4 US 2000 live trial; runner intentionally not started by agent |
| 2026-12-15 | Gold XAUUSD_op v4 package built: generated `data/history/assets/XAUUSD-op/synthetic-5s-ticks.csv` from Dec7-11 gold candles using the Dec14 live gold tick profile; built schema-7 datasets under `data/event_datasets/XAUUSD_op/v4_path/`; trained and promoted paper-scope package `data/models/event_xauusd/XAUUSD_op/v4` with manifest `data/models/XAUUSD_op/v4.json`; added `config/event_driven.xauusd.trained.json`; switched XAUUSD_op lane from manual to trained calibration and added its UTC+03:00 schedule in `settings.json`; evaluated train/Dec11/live holdout and all-chain grid | Owner requested a gold trained package and trade data on XAUUSD_op; demo-first rollout with trained packages only. No live manifest or `settings.live.json` change |
| 2026-12-15 | Extension v1.4 per-profile bridge port (superseded 2026-12-15: per-tab port in extension v1.5); `settings.demo.json` on `8767` with pinned demo balance `108121381` and gold-demo journal; added demo balance/journal settings support and tests | Live runner stays on `8766`; gold demo uses a second Chrome profile whose extension port is `8767` |
| 2026-12-15 | Extension v1.5 per-tab bridge port and per-tab operator state (superseded 2026-12-15: reverted in extension v1.6 to one Chrome profile per account) | Owner wanted two IQ Option tabs in one Chrome profile, but the per-tab port handshake did not connect in practice |
| 2026-12-15 | Gold demo lane prepared: `config/event_driven.xauusd.trained.json` uses `reentry_chain: chainF`; `XAUUSD_op` lane has explicit `stake: 1.0`; added `settings.demo.json` (mode demo, one trained gold lane, max_open_trades=1, $1 fixed stake); gold eval artifacts regenerated for chainF; added RUNBOOK gold demo commands | Owner requested gold ready for trading at $1 stake with chainF; demo uses trained package only. No gold live manifest or `settings.live.json` change |
| 2026-12-15 | One bridge port per account: `settings.demo.json` moved to `8767`, pinned demo balance `108121381`, demo journal `data/trade/gold-demo-orders.jsonl`; added `execution.demo_balance_id` and `demo_journal_path`; live runner stays on `8766` (superseded 2026-12-15: extension v1.5 routes bridge port per tab instead of per profile) | Owner runs live and demo accounts concurrently and chose one bridge port per account. Supersedes the single-endpoint 8766 rule for multi-account operation |
| 2026-12-15 | Added read-only/offline `tools eval_trade` reconstruction tool (`engines/research/trade_reconstruction.py`): asset + local time finds a trade or candidate and renders verdict, 180s tick walk narrative, signal/model receipt, logistic attribution, chain state, execution audit, price reconstruction, 1m bars/trends, same-trigger candidates/counterfactuals, optional historical analogs, and text/JSON/Markdown output | Owner requested repeatable trade-investigation cards after the 10:56 live loss review; tool defaults to asset schedule timezone, supports `--candidate`, never opens the bridge or trades |
| 2026-12-15 | Extension v1.6: reverted to one Chrome profile per account with profile-wide `iqBridgePort` in `chrome.storage.local`; extension connects to `ws://127.0.0.1:<port>` (IPv4-safe on macOS) and adds `http://127.0.0.1/*` host permission; added macOS separate `--user-data-dir` profile instructions to RUNBOOK | Per-tab port failed to connect (`8767` listener got no extension client); owner chose one Chrome profile per account. Separate user-data-dir instances prevent Chrome profile merging on macOS |
| 2026-12-15 | Extension v1.7 explicit port UX: top Bridge port card, no default auto-connect, unconfigured banner, port shown in header/offline message, versioned operator state V2 + legacy key cleanup | Reported popup stuck at `Runner offline` with unset port and stopped runner; explicit selection makes the target port and missing-runner condition visible |
| 2026-12-15 | Added optional payout-aware martingale sizing: `engines/risk/bust.py` generalized to N levels at 86% with dollar/cent rounding, `engines/risk/stake.py` adds `MartingaleStakePolicy`, persistent per-mode/account/asset state, settings validation, runtime integration in paper/Blitz, client `max_stake`, balance-per-rung guard, status/report fields, and `tools martingale calc|set|show|reset` | Fixed stake stays default; martingale is opt-in, supports arbitrary `max_level` (default 3), warns on full exposure, and backs up settings before write |
| 2026-12-15 | Refined martingale outcomes: draw holds level/streak; default `on_bust=reset` resets asset lane; `halt_scope=lane|account` added for `on_bust=halt`; persisted lane halt prevents that lane only; CLI `--on-bust`/`--halt-scope` and show/reset updated | Owner requested neutral draw, per-lane reset default, and configurable lane/account halt scope |
| 2026-12-15 | Added the US 2000 market schedule to the three remaining lanes (`USSPX500_N`, `USOUSD_op`, `DXY`) in `settings.json` ahead of training/preparing their packages | Owner confirmed all three follow the US 2000 schedule (UTC+03:00, 60s entry buffer, Mon 03:00-23:59, Tue-Fri 00:00-01:00 and 02:00-23:59, Sat/Sun closed) |
| 2026-12-15 | History backfill now seeds from live chart candle frames (`candle-generated`, nested `candles-generated`) and resolves the target symbol through the asset registry when no catalogue frame arrived, and routes get-candles to the owning tab; captured 5s candles for `USSPX500_N`, `USOUSD_op`, `DXY` and synthesized `synthetic-5s-ticks.csv` from them | Broker 5s history returned no bars before 2026-12-08 00:00:05, so the capture covers Dec 8-14 (five trading days) rather than Dec 7-14; synthetic ticks use measured live-profile tick sizes 0.005 / 0.0005 / 0.00001 and Dec 14 live tick density |
| 2026-12-15 | Trained and promoted v4 path-feature logistic packages for `USSPX500_N`, `USOUSD_op`, `DXY` on synthetic Dec 8-11 ticks with Dec 14 synthetic holdout (chainF, payout 0.86, cooldown 60s): packages `data/models/event_usspx500/USSPX500_N/v4`, `data/models/event_usoil/USOUSD_op/v4`, `data/models/event_dxy/DXY/v4`; manifests `data/models/{USSPX500_N,USOUSD_op,DXY}/v4.json`; configs `config/event_driven.{usspx500,usoil,dxy}.trained.json`; switched the three lanes in `settings.json` to trained mode; `runner.py check` passes all five lanes. Holdout Dec14 chainF: USSPX500_N 232 placed 54.74% win EV +0.0182 +$4.22 (max DD $15.12); USOUSD_op 96 placed 61.46% EV +0.1431 +$13.74 (max DD $6.56); DXY 166 placed 66.27% EV +0.2325 +$38.60 (max DD $8.28). Backtests under `data/event_datasets/{USSPX500_N,USOUSD_op,DXY}/v4_path/` (`v4_backtest_summary.{json,md}`, `eval_v4_*.json`, `reentry_chain_grid_v4.{json,md}`) | Owner requested runnable packages and Dec 14 holdout backtests for the remaining three assets. Results are one synthetic holdout day (plus a 1h live Dec14 check: SPX 2 placed 0 wins, oil/DXY 0 passed); live-tick edge remains unproven |
| 2026-12-16 | Added event-driven candidate context cards (schema 1.0.0) and `tools manual` walk/summary; ledger schema 2; explicit manual context gate config; reconciliation unmatched-confirmed reporting | Implementation agent |
| 2026-12-16 | Added `tools playbook` workflow (inventory/scan/profile/walk/draft/calibrate-scorecard/validate/freeze/verify/list/show), context card schema 1.1.0 path block, 10-family candidate universe, and frozen `config/playbooks/v1` bundle (2 validated, 8 watch) with initial 7-axis/17-point manual scorecard | Implementation agent |
| 2026-12-16 | Added runtime playbook matcher (`playbook_matcher.py`, matcher-policy overlay, setup/trigger/invalidation/risk decisions, vetoes, shadow/enforce wiring, ledger/signal/eval_trade rendering, `tools playbook match|evaluate-matcher`) and shared risk engine with dynamic conviction-scaled stake mode (`engines/risk/engine.py`, `stake.py`, execution/runner wiring, risk journaling, static policy snapshots) | Implementation agent |
| 2026-12-16 | Added signal-only execution policy/CLI, decision journal + reason codes, clear-winner candidate competition with signal conflicts, manual profile registry/router, `manual` replay/backtest/journal/compare/dataset tooling, eval_trade manual/model-receipt rendering, and manual/v5 context docs | Implementation agent |
| 2026-12-16 | Coexistence review fixes across manual/trained paths: shadow playbook rank neutrality, manual gate parity, v4 six-family compatibility with event2 opt-in, candidate_id journal linkage, unified replay journal/analytics, flat tick-walk neutral handling, placement-aware playbook validation/evaluation, dynamic balance cap/settings validation, signal-only hypothetical settlement, manual settings file and docs | Implementation agent |
| 2026-12-16 | Account-based schema 5 settings: `settings.json` rewritten with global `lanes` (identity/schedule/tick sizes), inline `signal_sets` (`trained_v4`, `trained_v4_live`, `manual`), and `accounts` (`demo` port 8767 balance 108121381; `live1` port 8766 pinned real balance). `settings.demo.json`, `settings.live.json`, `settings.manual.json`, `config/event_driven.*`, `config/cycle_driven.bch.rule.json`, and `config/manual_profiles.json` removed. New `config/manual/{profiles,scoring,balanced,trend_continuation,range_rotation}.json`. Live-scope manifests written for gold/SPX/oil/DXY. | Implementation agent |
| 2026-12-16 | Closeout before v5: fixed stale test references to deleted `config/event_driven.manual.json` (now `config/manual/scoring.json` / absolute `config/manual/balanced.json`), added missing-calibration validation test, documented schema-5 starting state and v4 legacy boundary in `docs/system/24_V5_MODEL_BUILD_PLAYBOOK.md`, added `docs/planning/v5-next-run-context.md`; v4 trained route is frozen legacy until v5 packages are built | Owner asked to close remaining review items and document enough context to resume v5 feature rebuild/training cleanly |
| 2026-12-16 | Unified runner/tool CLI: positional account command (`runner.py demo`, `live1`), mutually exclusive `--paper`/`--signal-only` modifiers, `--test` selects gitignored full-copy `settings.test.json`, `--settings`/`--i-understand-live`/`paper` command removed; runner check/asset-discover/replay take account; tools trade/martingale/history take positional account; offline tools load `settings.json`. | Implementation agent |
| 2026-12-16 | Documentation closeout for v5: `24_V5_MODEL_BUILD_PLAYBOOK.md` now starts with current schema-5 runtime/config/commands, local gitignored prerequisites, explicit v4 legacy boundary, and paper/signal-only rollout wording; added `docs/planning/v5-next-run-context.md` one-page handoff; replaced stale test refs to deleted `config/event_driven.manual.json`; added missing calibration file validation test | Owner requested a clean handoff for the next v5 feature-rebuild/training run and confirmation of manual/trained coexistence before closing out |
| 2026-12-16 | Probability bands finalized (4 bands with admission field; `edge_low` cap 1.0 allow_fixed; manual hard gate with unknown deny; journal `probability_band` replaces 5-point bucket); manual config auto-route on with shared scoring file; signal-only hypothetical settlements and account risk; tests added for accounts, bands, signal-only (578 tests). | Implementation agent |
| 2026-12-17 | Pre-five-asset manual search hardening: per-asset `config/manual/{asset}/search-policy.json` for `XAUUSD_op`, `US2000_N`, `USSPX500_N`, `USOUSD_op`, `DXY` with actual split dates; schedule-aware active hours from source synthetic tick corpus for discovery/holdout and live tick store for live validation (scheduled-open UTC hour with at least one tick); extracted shared pure scoring/band/veto/cooldown/cautious-condition core (`engines/signal/event_driven/manual_decision.py`, `engines/risk/condition.py`) used by runtime and `simulate_v2`; added `tools manual check-search` preflight and parity/coverage tests; search/validation write/report per asset and never edit `settings.json`; fixed canonical break-even band ladder. Preflight all five assets ready; DXY/US2000_N have discovery OOF rows above break-even (465/839), other three zero; no new five-asset search run yet. | Owner decision B for active-hour coverage (source tick corpus for discovery/holdout, tick store for live), shared tier constraints, fixed canonical ladder, shared pure core refactor, and profile-only writes |
| 2026-12-16 | Neutral v2 correction + v2 manual search: removed asset-fitted `scorecard.calibration.probabilities_by_total`, all shared family `score_offset`s, and gold evidence from `config/playbooks/v2/`; shared bundle is now deterministic axes + ten families + canonical break-even global fallback. Asset calibration moved into optional profile-local `calibration` block (day-blocked OOF Beta-Binomial/PAVA score table + optional per-family integer offsets `-3..+3` with support 200 / 3 days / 0.001 Brier gain). Added `config/manual/search-policy.json`, rewrote `tools/manual/search.py` discovery-only, added `tools/manual/v2_profiles.py` and read-only `tools/manual/validation.py` + `validate-profiles` CLI. Tier constraints: conservative 10-15/h DD $12 streak 5, balanced 12-18/h DD $22 streak 7, aggressive 12-24/h DD $35 streak 9; min 300 OOF decided, holdout min 220/260/300, live report-only >=30 warning, active hour = scheduled-open UTC hour with tick/candidate; profile bands never below break-even. Deleted pre-v2 gold profiles; v2 search found no feasible profile (max OOF probability ~0.506 < 0.537634) so no invalid profile was pinned and `signal_sets.manual` was removed from `settings.json`; reports under `data/analysis/manual/XAUUSD_op/profile_search.*`. | Owner correction: shared scorecard must never be fitted to any asset; break-even anchor belongs to global fallback/admission, asset discovery calibration belongs to the profile. Honest no-edge result accepted; do not lower break-even floors to create profiles |
| 2026-12-16 | Gold manual-profile rebuild: hour-control features copied (schema 6.1.0), direction-aware 180s walk evidence, full per-profile weights/caps/fitted curve/allowed families/derived bands in `config/manual/`, offline `tools manual fit-profiles` + `offline-backtest`, playbook scan lane tick-size fix, gold parquet rescanned, `settings.test.json` gold-only manual sandbox checked. Strict promotion found no qualifying profile (all experimental; no demo orders). | Implementation agent |
| 2026-12-16 | Static pinned manual profile + condition-risk envelope: deleted router/registry/auto-route/hysteresis and old profile variants; `signal_sets.manual.profiles.<symbol>` pins `config/manual/XAUUSD_op/balanced.json`; added `engines/risk/condition.py` and `condition_risk` validation, trigger condition gating/shadow tracking, risk-engine cautious fixed-only, journal `condition`, reason codes, offline condition analyzer; rebuilt gold profile (50 wait / 5 cautious conditions; 2 discovery trades, 0 holdout, 0 live; experimental). | Implementation agent |
| 2026-12-16 | Trained risk guardrails: shared `ConditionRiskController` used by manual and trained package paths; `risk_profiles` pinned per trained asset and required/validated at startup; trained cautious probability/expected-value floors, fixed-only/no ladder/dynamic, shadow recovery, condition journal/settlement updates; legacy trained inference fails closed with risk profile; `fit-trained-risk` generated five pinned profiles; tests added. | Implementation agent |
| 2026-12-16 | Gold three-tier manual profile search: `tools/manual/search.py` + `search-profiles` searched model variants, condition thresholds, probability floors, gates, cooldowns, risk budgets on discovery only; wrote `config/manual/XAUUSD_op/{conservative,balanced,aggressive}.json`, deleted `gold-v1.json`, pinned `balanced.json`; holdout/live reported for manual promotion. | Implementation agent |
| 2026-12-16 | Playbook v2 hard cut: added deterministic `scorecard_v2.py` (six binary-point axes max 15, no risk_expectancy input), shared day-blocked-OOF Beta-Binomial/PAVA `probabilities_by_total` table on gold discovery Dec 7-10, per-family integer `score_offset`, canonical 8-band schema (`below_breakeven` + `edge_low_1..3` + `edge_moderate_1..2` + `edge_high_1..2`; caps 1.0/1.0/1.0/1.0/1.25/1.5/1.75/2.0), frozen `config/playbooks/v2/{playbook,scorecard,bands,manifest}.json` + worked example; builder tool `tools playbook build-v2`, verify includes bands hash, `tools playbook explain` reproduces arithmetic. `settings.json`/`settings.py` require `playbook.version: v2` and production statuses; runtime matcher hard-cuts to v2 and journal rows carry full playbook/scorecard/bands/risk trail. Updated `matcher-policy.json` schema 2.0.0 to 8 bands/remove risk_expectancy sizing axis; local `settings.test.json` updated. Left legacy manual profile files and current trained risk profiles untouched; legacy manual band tables ignored, current trained risk profiles consume global fallback. Gold v2 evaluation: holdout 50.24% win/EV -0.0655, live 48.70%/-0.0942; table max 0.5038 below break-even so global fallback denies rubric candidates; no edge demonstrated. Added `tests/test_scorecard_v2.py`; full tests + docs check green. | Implementation agent |
| 2026-12-17 | Per-asset policies + schedule-aware coverage + shared pure decision core + preflight: five `config/manual/{asset}/search-policy.json` (actual split dates; discovery/holdout coverage from synthetic source tick corpus, live from tick store; scheduled-open UTC hour with >=1 tick), fixed canonical break-even ladder, shared `manual_decision.py`/cautious helper parity, `tools manual check-search`, per-asset search/validation reports, settings untouched; all five preflight READY and 623 tests pass. | Implementation agent |
| 2026-12-16 | Neutralized shared v2 (removed probabilities_by_total, score_offset, evidence from bundle; rebuilt neutral manifest/hashes), added profile-local calibration + family offsets, deterministic day-blocked OOF calibration fit, v2-native search policy/search/validation tooling, and updated tests/docs. Gold search returned all three tiers infeasible because OOF calibration max (~0.506) is below break-even 0.537634; deleted old gold manual profiles, removed `signal_sets.manual`, wrote profile_search report recording no feasible profile (no floor relaxation). Full tests + docs check green. | Implementation agent |
| 2026-12-17 | Added duplicate tick-frame ingress dedupe (`iqoption_api/ticks.py` broker-`at` identity per asset, `duplicate` counter, full-message fallback), multi-client overlap tracking and disconnect fallback in `ExtensionBridge`, tick-store cleanup for the contaminated 12:33–13:02 local window, tests, and docs updates. | Implementation agent |
| 2026-12-17 | 17-lane catalog + lane sets (`config/lane_sets/{non_otc,otc}.json`) + max-10 CLI selection; `tournament2.max_open_trades=3`/effective clamp; persistent per-account `bridge_daemon.py` auto-start + `tools bridge status|start|stop`; daemon-hosted `AccountCoordinator` and per-asset canonical tick collector; `IQ_RUNNER` runner client preserving `IQClient`/`TickFeed`; multi-run registry/status/popup/account stop; migrated `tools trade`, `tools history_data harvest`, `asset-discover` to daemon clients; added `tests/test_lane_portfolio_daemon.py` (all tests/doc check green; daemons stopped). | Implementation agent |
| 2026-12-17 | Martingale concurrency semantics: ladder anchor + fixed one-off concurrent/cautious trades, authoritative coordinator quote, max_concurrent_trades default 3, startup/graceful shutdown ladder reset for account and lane scopes, ladder audit journal, CLI/settings/tests updated. | Implementation agent |
| 2026-12-17 | Extension v1.11: daemon-only status heartbeat + separate popup daemon collection state so Data collection stays visible with no runner active; daemon safe publish timeouts, background exception resilience, atomic JSON retry/cleanup. | Implementation agent |
| 2026-12-17 | Extension v1.12: restored the original Data collection card renderer and fed it either live runner status or a live daemon-only snapshot when no runner is active; kept it updating every second from the daemon. Restored the Bridge port Apply button in detached dashboard mode via a higher-specificity CSS override. | Implementation agent |
| 2026-12-17 | Backfill harvesting: `--symbol` uses the registry name when no catalogue frame was captured, per-process request ids avoid concurrent collision, symbol-scoped runs write only the requested asset, and `--anchor-session` seeds the backfill anchor from an earlier capture; tests/docs updated. Collected Dec 9–16 5s history for all 10 non-OTC lanes (broker retention starts Dec 10 for seven new lanes; Dec 9 retained for US2000_N, XAUUSD_op, USOUSD_op). | Implementation agent |

---

## 13. Last Updated

**2026-12-17 — 17-lane portfolio, lane sets, persistent bridge daemon, account coordinator, and multi-run support.**

- **Martingale concurrency update:** account-scope ladder anchor + concurrent/cautious level-1 one-offs; cautious never mutates ladder; `max_concurrent_trades: 3` policy cap; startup and graceful shutdown reset both account and lane ladders; `data/trade/{account}-martingale.jsonl` audit; coordinator quote overrides stale local stake.

- **Catalog:** 17 global lanes (3 trading, 14 collect-only), `config/lane_sets/non_otc.json` (10) and `otc.json` (7), max 10 lanes per runner via `--lane-set`/`--lanes`/`--lane`; `US30_N`/`US100_N`/`DXY` dropped from active lanes; `tournament2.max_open_trades=3` with effective clamp; profiles/state/journals preserved.
- **Daemon:** `bridge_daemon.py` owns each account/port extension socket and `IQ_RUNNER` clients; auto-started by first runner/tool; stopped by `tools bridge stop`; fans out by `active_id`, routes commands to the owning tab, preserves duplicate/multi-tab fallback, and collects all configured catalog assets into `data/ticks` with per-asset leases.
- **Coordinator:** daemon-hosted shared open/pending slots/max-open, lane/account martingale ladder loaded from existing state, kill/halt propagation, serialized order journal, and atomic live day ledger; `RunnerBridgeClient`/`CoordinatorProxy` preserve runner/tool client interfaces.
- **Operations:** per-run registry `active-runners/<port>/<run>.json`, `tools runner status|stop` lists/stops all account runs, popup aggregates `runner_runs`/daemon collection/halt, `IQ_CONTROL stop` broadcasts all runners; `tools trade`, `tools history_data harvest`, and `runner.py asset-discover` use daemon clients.
- **Earlier same day:** Duplicate tick-frame ingress guard and tick-store cleanup (details below).

- **Dedupe:** `TickFeed` drops repeated deliveries of the same broker `candle-generated` frame per `active_id` using raw `msg.at` (10 s window; full-message hash 1 s fallback). Distinct same-price updates with a new `at` are preserved. `duplicate` is exposed in feed stats (`bridge_duplicate` in lane status).
- **Multi-tab safety:** `ExtensionBridge` tracks every client streaming each `active_id`, warns once when multiple tabs overlap, routes to a connected streaming client, and falls back to another connected streamer on disconnect. Overlapping tabs no longer alter path features or trade selection.
- **Cleanup:** removed duplicate rows from `data/ticks/{US2000_N,XAUUSD_op,USOUSD_op}/2026-12-17.csv` in the 12:33–13:02 local window (backups in `data/backups/tick-dedupe-20261217/`), leaving one tick per second; live order/report/decision records kept for audit.
- **Verification:** `655` unit tests pass; `tools/check_docs.py` passes; controlled bridge check on port 8768 with overlapping tabs confirmed duplicates are counted/dropped while unique ticks remain ~1/s per asset with normal non-zero price changes.
