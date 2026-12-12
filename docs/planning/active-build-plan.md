# Active Build Plan

Status: Planning

> The single active plan for IQ Option Bot. No item here is complete until its acceptance check passes. This document replaces the former `tick-runtime-rebuild.md`.

---

## Direction

1. **IQ Option Bot is not Pocket Auto v3.** Pocket Auto v3 is a concept donor: it solved features, signals, and training for a different broker. This repository borrows those concepts and vendors the needed engine code into `pocket_core/`.
2. **IQ trains its own models on its own data.** No Pocket-trained artifact is imported or transferred.
3. **Two build targets, in priority order:** the IQ Option API (history, then execution) and IQ-owned machine learning.
4. **Blitz only, demo first.** Fixed one-minute expiry on the wall-clock boundary; no real-money order path in this phase.

Trading scope for the whole plan: one asset, one open trade, fixed stake, no martingale.

---

## Architecture Target

```text
IQ Option page -> extension -> receiver -> TickData
  -> pocket_core Data Engine -> snapshot
  -> TriggerEngine -> candidate event
  -> iqoption_bot execution  -> paper settlement
  -> iqoption_api trade      -> Blitz order (demo)

broker history -> iqoption_api history -> dataset store (broker_seed)
live ticks     -> receiver             -> dataset store (live)
dataset -> IQ features -> IQ labels -> IQ model -> paper, then demo
```

Boundaries that must hold:

- `pocket_core/` is read-only and generated.
- `iqoption_api/` does not import `pocket_core` or `iqoption_bot`.
- The training corpus is live ticks; broker history is context.

---

## Track A — IQ Option API

| # | Milestone | Acceptance |
|---|---|---|
| A0 | Sever the donor artifact dependency: run the lane on `manual` event calibration so no imported package is required; relax `resolve_calibration` / `resolve_trained_package`; rename `asset.pocket_asset` → `asset.symbol` (value unchanged) | `runner.py check` and `runner.py replay` pass with no donor artifact present |
| A1 | API skeleton: `models.py`, `errors.py`, `Transport`, `FakeTransport` | unit tests pass with zero network |
| A2 | Extension send path: socket handle in `inject.js`, reverse channel in `content.js`, control channel in the receiver | a hand-sent frame appears in broker traffic; the paper lane is unchanged |
| A3 | History probe: candidate frames, raw capture, fixtures + sha256 manifest, session-eviction test | verdict table complete; [Broker History](../data/10_BROKER_HISTORY.md) populated with cited facts |
| A4 | History client: pagination, correlation, cache, dedupe, rate limit, `runner.py history` | Parquet written; rerun is a no-op; forming bar excluded |
| A5 | Assets and quotes: `active_id` ↔ name, payout, round boundary, availability | `asset_names.json` populated; `asset-discover` agrees |
| A6 | Blitz demo execution: journal-before-send, at-most-once, caps, broker position events | ≥20 demo orders; zero duplicates; zero unjournaled sends |
| A7 | Live execution adapter + parity report | paper-vs-broker disagreement measured over ≥50 demo trades |

---

## Track B — Dataset and IQ Models

Track B does not depend on Track A and starts immediately.

| # | Milestone | Acceptance |
|---|---|---|
| B1 | Dataset store: append-only Parquet, asset/date partitions, dedupe key, provenance, `runner.py dataset --status` | ticks land in `data/dataset/`; dedupe counters reported; crash leaves no partial part |
| B2 | Candidate export: event → pinned features → realized outcome | rows reconcile with the candidate ledger |
| B3 | Feature/label versions + purged walk-forward harness | `iq-features-v1`, `iq-labels-v1`; split reproducible from the manifest |
| B4 | First IQ artifact, `promotion_scope: paper` | manifest pins schema and vendored commit; validates on load |
| B5 | Promote to demo after A7 parity | disagreement and outcome rates recorded |

---

## Deviation From the Old Plan

The former plan said training stays in Pocket Auto v3 and artifacts are imported. That is superseded:

| Old | New |
|---|---|
| Import donor artifacts | Train in IQ on IQ data |
| `tools/sync_pocket.py --models` | Code sync only |
| Candle-close snapshots, four horizon classifiers, EV router | Event filter over candidate events, one Blitz expiry |
| `core16-v2` / `amt-v4` | Pinned vendored event feature schema |

Consequences accepted: IQ now owns the feature/label/split/calibration/artifact lifecycle, and the first model cannot exist until enough ticks are collected.

---

## Order of Work

```text
Documentation correction (this change)
  -> A0 (manual-mode bridge)   ||   B1 (dataset store)
  -> A1 (skeleton)             ||   B2..B4 (features, labels, training)
  -> A2 (extension send path)
  -> A3 (history probe) -> A4 (history client) -> A5 (assets, quotes)
  -> A6 (Blitz demo) -> A7 (parity) -> B5 (promote)
```

A0 and B1 are independent and account-safe. A3 is the riskiest human step: it requires one captured live frame set.

---

## Guardrails

- No broker order placement before A6; A6 is demo only.
- Journal the intent before sending; never retry a `buy`.
- Caps live in the API, not only in the caller.
- A kill switch and reconcile-on-start are prerequisites for demo, not for live.
- A `Current` doc never references removed code.

---

## Open Decisions

| Decision | Status |
|---|---|
| Session caps for A6 (max amount, max trades) | open — required before A6 |
| Default history transport (extension vs direct) | settled by the A3 eviction test |
| Multi-asset support | deferred; would change dataset partitioning |

---

## References

Re-check each donor source before adopting a pattern; do not import its runner.

- Donor event engine: `docs/system/09_SIGNAL_MODELS.md`, `engines/signal/registry.py`
- Donor model archive and schemas: `tools/optimizer/ml/model_archive.py`, `feature_schema.py`, `signal_model.py`

---

## Related Documentation

- [IQ Option API](../system/19_IQ_OPTION_API.md)
- [Broker History](../data/10_BROKER_HISTORY.md)
- [Dataset Store](../data/11_DATASET_STORE.md)
- [IQ Model Ownership](../system/20_IQ_MODEL_OWNERSHIP.md)
- [Paper Runtime and Engines](../system/18_PAPER_RUNTIME_AND_ENGINES.md)

---

*Last updated: 2026-12-12*
