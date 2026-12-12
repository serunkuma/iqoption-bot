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

The two active build targets are the **IQ Option API** (`iqoption_api/`) — broker history fetching and Blitz trade execution — and **IQ-owned machine learning** trained on IQ-collected ticks. See [Active Build Plan](docs/planning/active-build-plan.md).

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
| **IQ Option API** | The private in-repo package `iqoption_api/`: broker history and trade execution. | the donor project |
| **Vendored engine** | The generated `pocket_core/` snapshot. Provenance record, never hand-edited. | an installed dependency |
| **Concept donor** | Pocket Auto v3: a design source we borrow from. | an upstream of this repository |
| **Candidate event** | One evaluated setup the Signal Engine proposed. | a placed trade |
| **Blitz round** | A fixed one-minute market that expires on the wall-clock minute boundary. | `entry_time + 60` |
| **Paper trade** | A locally recorded trade with local-tick settlement. No broker order. | a demo or live order |

---

## 2. What This System Does

Four layers, in order:

1. **Tick ingress** — a Chrome extension forwards IQ Option WebSocket frames to `components/receiver.py`, which validates, stamps `received_at`, and exposes accepted events. Unique to this repository.
2. **Data Engine** — `pocket_core/` turns ticks into clock-aligned candles, tick profiles, and a market snapshot. Concept borrowed from the donor project.
3. **Signal Engine** — `pocket_core/` evaluates the snapshot and proposes candidate events. Concept borrowed from the donor project.
4. **Execution Engine** — `engines/execution/` settles paper trades today. Broker execution through `iqoption_api/` is the active target.

**Not implemented:** broker order placement, a complete risk manager or kill switch, multi-instrument rotation, and any demonstrated edge on real data. Never describe this as a working trading bot.

Trading is **Blitz only**: fixed one-minute expiry on the wall-clock boundary. Start on the demo account.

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
├── iqoption_api/                   # Planned: broker history + trade execution (see docs/system/19)
├── engines/
│   ├── market/                     # Asset registry, receiver -> TickData feed
│   ├── signal/                     # Calibration, package preflight, event runtime
│   ├── execution/                  # Execution protocol, paper engine, settlement
│   ├── risk/                       # Fixed stake
│   ├── storage/                    # Runs, journals, candidates, dataset writer
│   └── telemetry/                  # Heartbeat and event lines
├── tools/                          # CLI hub: python -m tools <command>
│   ├── __main__.py
│   ├── history_data/               # Data acquisition: record | status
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

Paper trading is on hold until an IQ-trained artifact exists. Tick capture runs through the data-history tool.

```powershell
# Capture live ticks to data/history/{asset}/{date}/part-NNNN.csv
.\.venv\Scripts\python.exe -m tools history_data record

# Rows, span, parts, and dedupe counters
.\.venv\Scripts\python.exe -m tools history_data status

# Reverse engineering: record every browser frame, label actions, review
.\.venv\Scripts\python.exe -m tools history_data listen
.\.venv\Scripts\python.exe -m tools history_data mark "page_load"
.\.venv\Scripts\python.exe -m tools history_data review --write
.\.venv\Scripts\python.exe -m tools history_data assets --write
.\.venv\Scripts\python.exe -m tools history_data handshake

# Broker history ranges (needs the discovered frame), plus inspection
.\.venv\Scripts\python.exe -m tools history_data fetch --days 30 --dry-run
.\.venv\Scripts\python.exe -m tools history_data status
```

Broker `fetch` and `probe` fail closed until the history request frame is discovered from a capture. `--dry-run` always works.

Only one process may own the receiver port (`8765`) at a time. The capture listener uses `8766`, so discovery and capture never fight over the paper lane.

The ssid comes from `IQ_SSID` or the gitignored `ssid.env`; it is never logged or committed.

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
pocket_core Data Engine -> iqoption_api/ history  -> data/history  -> IQ-owned models
engines/signal     -> iqoption_api/ trade    -> Blitz order (demo first)
```

There is no root-level `engines/` package collision: the vendored engine is namespaced under `pocket_core`, so `engines/` is free to be IQ-owned. `iqoption_api/` must not import `pocket_core`.

---

## 6. Configuration

`settings.json` is a single typed document validated by `settings.py`. Unknown keys, wrong types, and unsafe modes raise `SettingsError`.

| Section | Key | Meaning |
|---------|-----|---------|
| — | `schema_version` | Settings schema version |
| — | `mode` | Must be `paper` in this slice |
| `asset` | `active_id` | Optional override; resolved from the asset registry when null |
| `asset` | `symbol` | **Primary identity**, e.g. `BTCUSD_otc` |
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

The symbol is the identity; `active_id` is a wire detail. The registry at `asset_names.json` is generated from a captured instrument catalogue by `tools history_data assets --write`, and `AssetRegistry` resolves id ↔ name at runtime. A frame whose id does not resolve to the configured symbol is rejected, never silently attributed to it.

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
| Blitz round | Fixed one-minute market; expires on the wall-clock minute boundary |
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
| 2026-12-12 | History and execution live in a private `iqoption_api/` package | One boundary for broker protocol; the bot keeps risk and selection |
| 2026-12-12 | Asset name is the identity; `active_id` is resolved from a captured catalogue | Ids are re-listed by the broker and unreadable; every other layer already keys on the name |

### Known Limitations

- Frame semantics, real tick cadence, and feed completeness are unverified.
- Paper decisions exist, but no broker execution, complete risk manager, or kill switch.
- No introduced-model edge on real data has been demonstrated.
- Broker history depth, rate limits, and tick backfill availability are unknown until probed.
- Historical ticks cannot be backfilled, so the training corpus starts when collection starts.
- Single instrument only; the feed filters to one `active_id`.
- No IQ-trained artifact exists yet; the lane currently runs a trained-mode package imported earlier.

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
- Treating a Blitz expiry as `entry_time + 60` instead of the minute boundary.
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
2. **Do not overstate the system.** Paper decisions exist; broker execution and a validated edge do not.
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
16. **`pocket_core/` is read-only.** IQ-specific behaviour lives in `engines/` or `iqoption_api/`.
17. **`iqoption_api/` must not import `pocket_core`.** It is a broker-protocol layer.
18. **Capture through `tools history_data`.** Do not add a second capture path or bind port `8765` twice.
19. **Every wire-protocol claim cites a fixture hash.** No guessed frame names.
20. **Journal the order intent before sending.** Never retry a `buy` frame.
21. **Keep paper risk fixed.** One open trade, fixed stake, no martingale, no sequence tracker.
22. **Wait for live warmup.** Do not replay historical ticks to fake readiness.
23. **Keep `broker_seed` and `live` provenance distinct** in every dataset and artifact.
24. **Pin the feature schema in every model manifest.** A schema or vendored-commit change invalidates old artifacts.
25. **Blitz only, demo first.** No real-money order path until the validation gate and kill switch exist.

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

---

## 13. Last Updated

**2026-12-12 — documentation correction pass**
