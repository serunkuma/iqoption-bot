# Documentation Index

Status: Current

> File finder for the project. Every link below resolves to a file that exists, and every doc here carries a status label. Both are enforced by `tools/check_docs.py`.

---

## Start Here

- [Orientation](00_ORIENTATION.md) — **Read this first.** The four layers, what is proven vs assumed, and a reading order

**Use when:** You are new to the repository or returning after a break.

---

## Concepts — Why We Built It This Way

- [Concepts guide](concepts/README.md) — What belongs in this category
- [Auction Market Theory](concepts/05_AUCTION_MARKET_THEORY.md) — Balance/imbalance, acceptance/rejection, tick-density proxy, OTC caveat

**Use when:** You need the reasoning behind the design.

---

## Data — What Flows Through the System

- [Data guide](data/README.md) — What belongs in this category
- [Tick Stream Contract](data/01_TICK_STREAM.md) — Tick envelope, fields, buffering, `received_at`, event semantics
- [Asset Identities](data/02_ASSET_IDENTITIES.md) — Name-first identity, the generated registry, and `active_id` resolution
- [1-Minute Candle Aggregation](data/03_CANDLE_AGGREGATION.md) — Whole-minute bucketing and forming bars
- [TPO and Value Area](data/04_TPO_VALUE_AREA.md) — POC/VAH/VAL rules and worked example
- [Labels, Payouts, and EV](data/06_LABELS_PAYOUTS_AND_EV.md) — Blitz expiry labels, breakeven, payout arithmetic
- [Model Inputs](data/09_MODEL_INPUTS.md) — The event feature schema and its pin
- [Broker History](data/10_BROKER_HISTORY.md) - Scrolling the chart, request/response pairing, timeframe trade-offs, validation
- [Dataset Store](data/11_DATASET_STORE.md) - Canonical candles, derived ticks, 5s bars, provenance, what history cannot support
- [AMT Feature Specification](data/05_AMT_FEATURE_SPEC.md) — Historical: the removed AMT feature stack
- [Tick Store](data/07_TICK_STORE.md) - The canonical live tick corpus (`data/ticks`), its schema, writer, and gaps
- [Manual Labels and Decision Journal](data/12_MANUAL_LABELS_AND_DECISION_JOURNAL.md) - Decision journal/label schema, causality rules, and learning-loop dataset contract
- [Snapshots and Continuity](data/08_SNAPSHOTS_AND_CONTINUITY.md) — Historical: the removed candle-close sampler

**Use when:** You need exact data contracts, formulas, or schemas.

---

## System — How We Built It

- [System guide](system/README.md) — What belongs in this category
- [System Overview](system/01_OVERVIEW.md) — Current architecture and scope
- [Components](system/02_COMPONENTS.md) — Component map and boundaries
- [Configuration](system/03_CONFIGURATION.md) — `settings.json` schema and validation
- [Interfaces](system/04_INTERFACES.md) — Receiver envelope, IQ contracts, the planned API
- [Testing Strategy](system/05_TESTING.md) — What the suite covers and what it does not
- [Security and Safety](system/06_SECURITY.md) — Secrets, live-trading safety, legal notes
- [Data Pipeline](system/07_DATA_PIPELINE.md) — Tick ingress to dataset
- [ML Pipeline](system/08_ML_PIPELINE.md) — IQ-owned event dataset, training, and evaluation on the 5s grid
- [Model Validation](system/09_MODEL_VALIDATION.md) — Training gate and promotion criteria
- [Limitations and Backlog](system/10_LIMITATIONS_AND_BACKLOG.md) — Gaps and prioritised improvements
- [Runtime and Entry Point](system/11_RUNTIME_AND_ENTRYPOINT.md) — Real commands and wiring
- [Event Model Artifact](system/12_MODEL_SUITE.md) — Planned: one event model, manifest, schema pin
- [Execution and Resolution](system/14_EXECUTION_AND_RESOLUTION.md) — Paper local settlement and demo Blitz broker execution
- [Paper Runtime and Engines](system/18_PAPER_RUNTIME_AND_ENGINES.md) — Paper lane end to end: warmup, settlement, storage
- [Signal Engines](system/21_SIGNAL_ENGINES.md) - The event and cycle engines, the lane switch, and the bars-only report
- [Logging and Reporting](system/22_LOGGING_AND_REPORTING.md) - Run events, run log, JSON/Markdown/HTML report, broker reconciliation
- [Manual Mode and Decision Journal](system/23_MANUAL_MODE_AND_DECISION_JOURNAL.md) - Shadow/replay/signal-only manual workflows, reason codes, profiles, candidate competition, and operator commands
- [V5 Model Build Playbook](system/24_V5_MODEL_BUILD_PLAYBOOK.md) - Next-run checklist from feature selection through paper/live packaging
- [V5 Trained Mode Operator Manual](system/25_V5_TRAINED_MODE_OPERATOR_MANUAL.md) - How v5 trained mode works, record map, and trade-review questions with `eval_trade`
- [V6 V3 Playbook and Scorecard Spec](system/26_V6_V3_PLAYBOOK_SCORECARD_SPEC.md) - Broker-primary labels, event-level dataset, causal v6 features, discovery/validation gates, frozen v3 bundle, handoff contracts
- [V4 Price-Only Playbook and Scorecard Spec](system/27_V4_PRICE_PLAYBOOK_SCORECARD_SPEC.md) - Asset-specific 5s price-only playbook/scorecard, exact 60s Blitz simulation, 17-asset research watch layers, fail-closed gates
- [Signal Engine v6 Specification](system/28_SIGNAL_V6_ENGINE_SPEC.md) - Shared `signal_v6` engine with v4 playbook adapter, manual/trained modes, native v6 trained package schema 9, dataset/training CLI, and fail-closed gates
- [IQ Option API](system/19_IQ_OPTION_API.md) - Blitz order placement through the extension bridge, with the captured frame shape and safety limits
- [IQ Model Ownership](system/20_IQ_MODEL_OWNERSHIP.md) — Planned: schemas, labels, splits, calibration, manifests
- [Signal Router](system/13_SIGNAL_ROUTER.md) — Historical: the removed EV router
- [Reports and Diagnostics](system/15_REPORTS_AND_DIAGNOSTICS.md) — Historical: the removed report bundle
- [Streaming Runtime and Store](system/16_STREAMING_RUNTIME_AND_STORE.md) — Historical: the removed streaming store

**Use when:** You need to implement, operate, or debug the system.

---

## Planning — How We’re Building It

- [Active Build Plan](planning/active-build-plan.md) - The single active plan: history harvesting, dataset export, IQ-owned models
- [Playbook Branching and Versioning Policy](planning/playbook-branching-policy.md) - Three-branch rule: `main` v4 trading, `v3-research` research/testing (v3.1/v3.2), `v5-playbook` improvements; shared data/engine rules; expiry scope
- [V6 Signal Engine Architecture](planning/v6-signal-engine-architecture.md) - Clean ground for shared Signal Engine v6 with pluggable v4/v3/v5 playbook adapters, shared `data/`, and first v4 parity slice
- [V5 Playbook + Scorecard Context](planning/v5-playbook-scorecard-context.md) - Baseline numbers, improvement pillars, "better than v4" gates, expanded data capture, and backlog
- [V5 Next-Run Context](planning/v5-next-run-context.md) - One-page handoff for the next trained model-building run (schema 8)
- [Historical: Phase 3 ML Pipeline](planning/phase-3-ml-pipeline-and-validation.md) — Superseded IQ training plan; IQ now owns training
- [Historical: ML Runtime and Signal Selection](planning/ml-runtime-and-signal-selection.md) — Superseded router design; the event filter concept survives
- [Historical: Phase 1 Tick Capture](planning/phase-1-tick-capture-hardening.md) — Former receiver/store plan
- [Historical: Phase 2 Analytical Layer](planning/phase-2-candles-and-amt-features.md) — Retired candle/AMT plan
- [Historical: Phase 4 Execution](planning/phase-4-execution-and-operations.md) — Former runtime and execution plan
- [Historical: Streaming Runtime Migration](planning/streaming-runtime-and-store.md) — Former streaming implementation record

**Use when:** You need to know what comes next or what “done” means.

---

## Research and Historical

- [Research guide](research/README.md) — Convention for historical notes
- [Donor Absorption Record](reference/DONOR_ABSORPTION.md) — The one-off absorption of the donor engine code into `engines/`
- [AMT on OTC — Reality Check](research/AMT_ON_OTC.md) — Why AMT on OTC is a hypothesis and what to test
- [PoC Validation — 2026-11-18](research/POC_VALIDATION_2026-11-18.md) — What the first live capture proved and did not prove
- [AMT Reference Implementation Review — 2026-11-18](research/AMT_REFERENCE_IMPLEMENTATION_2026-11-18.md) — Review of an external reference implementation
- [Legacy IQ Roadmap](planning.md) — Former AMT/ML roadmap

**Use when:** You are investigating why a decision was made or what failed.

---

## Operations and Project Entry Points

- [README](../README.md) — Project overview and quick start
- [AGENTS.md](../AGENTS.md) — Single source of truth for agents and developers
- [RUNBOOK.md](../RUNBOOK.md) — Operating capture and the paper lane
- [Tools](../tools/README.md) — CLI hub and tool conventions

**Use when:** You are setting up, running, or operating the system.

---

## Status Legend

- **Status: Current** — Authoritative and runnable today.
- **Status: Planning** — Designed or scheduled, not implemented.
- **Status: Historical** — Kept for context; do not follow as current.

A `Current` doc must not reference removed code. The checker enforces this.

---

## Quick Find

| Topic | Doc |
|-------|-----|
| New to the project | [00_ORIENTATION.md](00_ORIENTATION.md) |
| The canonical vocabulary | [../AGENTS.md](../AGENTS.md) |
| Capture ticks now | [../tools/README.md](../tools/README.md) |
| Captured data layout | [data/11_DATASET_STORE.md](data/11_DATASET_STORE.md) |
| Every settings key | [system/03_CONFIGURATION.md](system/03_CONFIGURATION.md) |
| How to run each command | [system/11_RUNTIME_AND_ENTRYPOINT.md](system/11_RUNTIME_AND_ENTRYPOINT.md) |
| Active build plan | [planning/active-build-plan.md](planning/active-build-plan.md) |
| What one tick means | [data/01_TICK_STREAM.md](data/01_TICK_STREAM.md) |
| How POC/VAH/VAL are computed | [data/04_TPO_VALUE_AREA.md](data/04_TPO_VALUE_AREA.md) |
| Blitz expiry and payout math | [data/06_LABELS_PAYOUTS_AND_EV.md](data/06_LABELS_PAYOUTS_AND_EV.md) |
| The event feature schema | [data/09_MODEL_INPUTS.md](data/09_MODEL_INPUTS.md) |
| Broker history protocol | [data/10_BROKER_HISTORY.md](data/10_BROKER_HISTORY.md) |
| Dataset layout and provenance | [data/11_DATASET_STORE.md](data/11_DATASET_STORE.md) |
| The broker API boundary | [system/19_IQ_OPTION_API.md](system/19_IQ_OPTION_API.md) |
| How a trade resolves | [system/14_EXECUTION_AND_RESOLUTION.md](system/14_EXECUTION_AND_RESOLUTION.md) |
| Run report and reconciliation | [system/22_LOGGING_AND_REPORTING.md](system/22_LOGGING_AND_REPORTING.md) |
| Validation gate | [system/09_MODEL_VALIDATION.md](system/09_MODEL_VALIDATION.md) |
| What to improve first | [system/10_LIMITATIONS_AND_BACKLOG.md](system/10_LIMITATIONS_AND_BACKLOG.md) |
| Operating the system | [../RUNBOOK.md](../RUNBOOK.md) |
| Reviewing a trade or candidate | [system/25_V5_TRAINED_MODE_OPERATOR_MANUAL.md](system/25_V5_TRAINED_MODE_OPERATOR_MANUAL.md) |
| V6 / v3 playbook and scorecard | [system/26_V6_V3_PLAYBOOK_SCORECARD_SPEC.md](system/26_V6_V3_PLAYBOOK_SCORECARD_SPEC.md) |
| V4 price-only playbook and scorecard | [system/27_V4_PRICE_PLAYBOOK_SCORECARD_SPEC.md](system/27_V4_PRICE_PLAYBOOK_SCORECARD_SPEC.md) |

---

*Last updated: 2026-12-12*
