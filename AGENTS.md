# IQ Option Bot — Agent Guide

Status: Current

> **This file is the single source of truth for any AI agent or developer working in this repository.** Read it fully before making changes. Keep it current when architecture, commands, or decisions change.

---

## Rebuild Status

This repository trades **IQ Option**, not Pocket Option. The previous root `runner.py` and the singular `engine/` package have been intentionally removed from the working tree. Do not restore them or rely on their old commands, `config/default.toml`, `core16-v2`, or `amt-v4`.

The current runnable path is **paper only**:

- Ticks arrive from IQ Option through the Chrome extension and `components/receiver.py`.
- `runner.py paper` consumes them, runs the vendored event engine in `pocket_core/`, and settles paper trades on local ticks.
- `runner.py` exposes `paper`, `check`, `asset-discover`, and `replay`.

The active build target is the **history pipeline**: scroll the chart, harvest candles, derive ticks, and train IQ-owned models on them. A broker order path is a later target and no longer has a package scaffold.

### IQ Option Bot is not Pocket Auto v3

Pocket Auto v3 is a separate project for a different broker. It solved feature construction, signal generation, and model training. This repository **borrows those concepts**; it does not import Pocket's runner, does not install Pocket at runtime, and does not transfer Pocket-trained artifacts.

Two things are unique to IQ Option Bot:

1. **Tick ingress** — the WebSocket / receiver boundary feeding tick-by-tick data.
2. **The execution engine** — Blitz orders, positions, and broker settlement through the IQ Option API.

IQ trains its own models on its own data and owns its own dataset and artifacts.

---

## 1. Canonical Vocabulary

Use these terms exactly. Do not invent synonyms in individual documents.

| Term | Means exactly | Never means |
|---|---|---|
| **Tick ingress** | Chrome extension → `components/receiver.py` → `runner.py`. Unique to this repository. | a Pocket Auto feature |
| **Data Engine** | Ticks → candles, tick profiles, market snapshot. Concept borrowed; code vendored in `pocket_core/`. | "Pocket Auto 3" |
| **Signal Engine** | Context → candidate events and signals. Concept borrowed; vendored in `pocket_core/`. | the whole bot |
| **Execution Engine** | Blitz order placement, position tracking, settlement. Unique to this repository. | paper bookkeeping only |
| **IQ Option API** | The private in-repo package `iqoption_api/`: Blitz order placement through the extension bridge. | the donor project |
| **Vendored engine** | The generated `pocket_core/` snapshot. Provenance record, never hand-edited. | an installed dependency |
| **Concept donor** | Pocket Auto v3: a design source we borrow from. | an upstream of this repository |
| **Candidate event** | One evaluated setup the Signal Engine proposed. | a placed trade |
| **Blitz round** | A rolling binary contract that expires `created + expiration_size` seconds after the broker accepts it. | a wall-clock minute boundary |
| **Paper trade** | A locally recorded trade with local-tick settlement. No broker order. | a demo or live order |

---

## 2. What This System Does

Four layers, in order:

1. **Tick ingress** — a Chrome extension forwards IQ Option WebSocket frames to `components/receiver.py`, which validates, stamps `received_at`, and exposes accepted events. Unique to this repository.
2. **Data Engine** — `pocket_core/` turns ticks into clock-aligned candles, tick profiles, and a market snapshot. Concept borrowed from the donor project.
3. **Signal Engine** — `pocket_core/` evaluates the snapshot and proposes candidate events. Concept borrowed from the donor project.
4. **Execution Engine** — `iqoption_api/` places demo Blitz orders through the extension bridge; `engines/execution/` settles paper trades.

**Not implemented:** real-money order placement, signal-to-order automation, a complete risk manager, multi-instrument rotation, and any demonstrated edge on real data. Never describe this as a working trading bot.

Trading is **Blitz only**: a rolling contract that expires `created + expiration_size` seconds after the broker accepts it. Start on the demo account.

---

## 3. Repository Layout

```text
iqoption-bot/
├── runner.py                       # paper | check | asset-discover | replay
├── settings.py                     # Typed settings loader
├── settings.json                   # Asset, signal, receiver, execution, storage, telemetry
├── asset_names.json                # Generated asset registry: active_id -> name + metadata
├── config/
│   └── event_driven.btcusd.paper.json   # Event calibration overlay
├── pocket_core/                    # Vendored Data + Signal engine snapshot (generated; do not edit)
├── iqoption_api/                   # Blitz orders, protocol shapes, frame inspector, bridge
│   ├── transport.py                # ws 8766 bridge, shared with the history tool
│   ├── protocol.py                 # frame builders and parsers
│   ├── client.py                   # IQClient facade
│   ├── inspect.py                  # read a frame log: orders, replies, settlements
│   └── README.md                   # package reference: every verified frame shape
├── engines/
│   ├── market/                     # Asset registry, receiver -> TickData feed
│   ├── signal/                     # Calibration, package preflight, event runtime
│   ├── execution/                  # Execution protocol, paper engine, settlement
│   ├── risk/                       # Fixed stake
│   ├── storage/                    # Runs, journals, candidates, dataset writer
│   └── telemetry/                  # Heartbeat and event lines
├── tools/                          # CLI hub: python -m tools <command>
│   ├── __main__.py
│   ├── history_data/               # Data acquisition: harvest | status
│   ├── trade/                      # Demo Blitz orders: balance | positions | buy | watch | inspect
│   ├── check_docs.py
│   ├── install_hooks.py
│   ├── pocket_sync.json
│   ├── sync_pocket.py
│   └── discover_asset.py
├── components/receiver.py          # IQ tick-feed boundary
├── chrome-extension/               # MV3 extension: inject.js (MAIN world), content.js (forwarder)
├── data/                           # Local artifacts (gitignored)
├── tests/                          # Focused unittest coverage
└── docs/                           # Documentation tree (start at docs/00_ORIENTATION.md)
```

`data/` is local and gitignored. `pocket_core/` and `pocket_core/SYNC_MANIFEST.json` are tracked provenance.

`engines/` and `settings.py` live at the repository root. The donor checkout is namespaced under `pocket_core`, so a root-level `engines` package cannot shadow anything.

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

The capture listener uses port `8766`, so it never conflicts with the paper lane on `8765`.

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

The history tool and the trade tool both use port `8766`, so run one at a time.

### Paper lane (on hold)

```powershell
# Discover the IQ active_id; do not run alongside any other receiver
.\.venv\Scripts\python.exe runner.py asset-discover

# Validate settings, calibration, and the event package
.\.venv\Scripts\python.exe runner.py check

# Deterministic fixture replay, no browser
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\btcusd_ticks.jsonl --data-root .tmp\paper-replay

# Live paper lane (extension + receiver)
.\.venv\Scripts\python.exe runner.py paper
```

### Tests and documentation

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
.\.venv\Scripts\python.exe tools\check_docs.py
```

### Extension

1. Open `chrome://extensions`, enable Developer mode.
2. **Load unpacked**, select `chrome-extension/`.
3. Open or reload an IQ Option page. The forwarder reconnects every two seconds and queues up to 500 messages while disconnected.

---

## 5. Architecture

```text
IQ Option Traderoom
  -> chrome-extension/inject.js      (MAIN world; observes the page WebSocket)
  -> window.postMessage              (source = IQ_TICK_BRIDGE)
  -> chrome-extension/content.js     (validated forwarder, reconnect + queue)
  -> ws://localhost:8765
  -> components/receiver.py          (validate, stamp received_at, buffer, sink)
  -> engines/market/    (normalize to TickData; filter active_id)
  -> engines/signal/    (pocket_core Data Engine + TriggerEngine)
  -> engines/execution/ (paper settlement)
  -> journals, telemetry, run store
```

Planned additions:

```text
chart history -> tools history_data harvest -> candles + derived ticks -> IQ-owned models
signal        -> (future) broker order      -> Blitz (demo first)
```

`engines/` is a root package; the vendored engine is namespaced under `pocket_core`, so there is no shadowing.

---

## 6. Configuration

`settings.json` is a single typed document validated by `settings.py`. Unknown keys, wrong types, and unsafe modes raise `SettingsError`.

| Section | Key | Meaning |
|---------|-----|---------|
| — | `schema_version` | Settings schema version |
| — | `mode` | Must be `paper` in this slice |
| `asset` | `active_id` | Optional override; resolved from the asset registry when null |
| `asset` | `symbol` | **Primary identity**, e.g. `BCHUSD_otc` |
| `asset` | `display_name` | Human-readable label |
| `signal` | `calibration_path` | Event calibration overlay |
| `receiver` | `host`, `port` | Receiver bind address and port |
| `execution` | `stake` | Fixed stake |
| `execution` | `payout` | Required payout; paper mode fails without it |
| `execution` | `max_open_trades` | One open trade |
| `execution` | `settlement_grace_seconds` | Lateness allowed before `late_estimate` |
| `execution` | `cooldown_seconds` | Pause after a resolved trade |
| `storage` | `data_root`, `run_root`, `ledger_root`, `chain_root`, `model_root`, `manifest_root`, `history_root`, `datasets_root` | Local artifact roots |
| `telemetry` | `heartbeat_seconds` | Heartbeat interval |

Receiver host and port may be overridden per run; other receiver constants stay in `components/receiver.py`.

The symbol is the identity; `active_id` is a wire detail. The registry at `asset_names.json` is resolved from the captured instrument catalogue during `history_data harvest`, and `AssetRegistry` resolves id ↔ name at runtime. A frame whose id does not resolve to the configured symbol is rejected, never silently attributed to it.

---

## 7. Domain Concepts

| Concept | Definition |
|---------|------------|
| Tick event | One accepted live price update forwarded by the extension; not an exchange trade print |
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
| 2026-12-12 | Vendor the event-lane parts into `pocket_core/` through `tools/sync_pocket.py` | Two independent repos; a pinned allowlist makes the snapshot reviewable |
| 2026-12-12 | Run the paper lane with the vendored event trigger directly, fixed stake, one open trade, local-tick settlement | Keeps data/signal logic vendored while IQ owns execution and settlement |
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

### Known Limitations

- History is **bars, not ticks**: no tick density, no real POC, no volume (`volume` is `0` on every frame).
- Training features from history are structure-only; derived ticks are a compatibility view, not observations.
- Scrollback depth is whatever the platform serves; the report shows the oldest bar reached.
- Paper decisions exist, and demo Blitz orders are verified; there is no real-money path, no signal-to-order automation, and no complete risk manager.
- Blitz has a 30-second expiry floor; a one-second contract is not offered by this broker.
- No IQ-trained model artifact and no training pipeline yet.
- No introduced-model edge on real data has been demonstrated.
- Single instrument per capture; the paper lane filters to one `active_id`.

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

### Anti-Patterns

- Describing IQ Option Bot as Pocket Auto v3, or `pocket_core/` as "the engine we run".
- Importing or transferring Pocket-trained artifacts.
- Training on broker candles when tick-profile features are used at inference.
- Hand-editing `pocket_core/`; change the donor or `tools/pocket_sync.json` and re-sync.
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
2. **Do not overstate the system.** Demo Blitz orders work; a validated edge and a real-money path do not.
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
15. **Use the vendored event trigger directly.** Do not add the donor's `ModelRunner`, arbiter, or a second signal path.
16. **`pocket_core/` is read-only.** IQ-specific behaviour lives in `engines/` or `tools/`.
17. **Collect history by scrolling.** Do not add a send path for history; the page already asks for it.
18. **Candles are canonical.** Never delete `candles-*s.csv`; derived ticks are reproducible.
19. **Never call derived ticks observations.** They carry `provenance=candle_derived` and `ohlc4-v1`.
20. **Capture through `tools history_data harvest`.** Do not add a second capture path or bind the capture port twice.
21. **Every wire-protocol claim cites a fixture hash.** No guessed frame names.
22. **Journal the order intent before sending.** Never retry a `buy` frame.
23. **Keep paper risk fixed.** One open trade, fixed stake, no martingale, no sequence tracker.
24. **Wait for live warmup.** Do not replay historical ticks to fake readiness.
25. **Keep `broker_seed` and `candle_derived` distinct** in every dataset and artifact.
26. **Pin the feature schema in every model manifest.** A schema or vendored-commit change invalidates old artifacts.
27. **Blitz only, demo first.** No real-money order path until the validation gate and kill switch exist.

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

---

## 13. Last Updated

**2026-12-13 — payout quoted from the broker, 30-second floor measured, demo orders verified**
