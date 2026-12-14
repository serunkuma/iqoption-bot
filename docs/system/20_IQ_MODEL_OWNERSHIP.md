# IQ Model Ownership

Status: Planning

> IQ Option Bot trains its own models on its own data. This document defines what IQ owns, how an artifact is versioned, and the contract that prevents train/serve skew.

---

## Why IQ Owns Training

Pocket Auto v3 trained on a different broker's data. IQ's tick stream has different cadence, different gaps, and a synthetic OTC instrument. A model trained elsewhere would be a model for a different market.

So IQ owns the lifecycle it needs: **features, labels, splits, calibration, artifacts, and promotion.** The Data Engine and both signal engines were absorbed once from the donor and are ordinary IQ-owned code under `engines/`; see [Donor Absorption Record](../reference/DONOR_ABSORPTION.md).

---

## What IQ Owns

| Item | Version identifier | Notes |
|---|---|---|
| Feature extraction | `feature_schema` (owned) | `engines/data/` and `engines/signal/` |
| Label definition | `iq-labels-v1` | outcome at Blitz expiry |
| Split policy | recorded in manifest | purged walk-forward, embargo |
| Calibration | recorded in manifest | isotonic or Platt |
| Artifact format | `iq-artifact-v1` | joblib + JSON manifest |
| Promotion gate | [Model Validation](09_MODEL_VALIDATION.md) | paper → demo |

The absorbed engines are editable. A change to a feature builder or a decision rule is a repository change under review, not an external sync.

---

## The Anti-Skew Contract

> An artifact manifest pins the `feature_schema` version **and** the engine source it was trained against. If either changes, the artifact is invalid and the lane fails closed.

This is the single most important rule here. A feature change that silently ships with an old model produces confident nonsense.

```json
{
  "format": "iq-artifact-v1",
  "asset": "BCHUSD_otc",
  "engine": "cycle_driven",
  "label_version": "iq-labels-v1",
  "feature_schema": "2.0.0",
  "engine_source": "absorbed:2026-12-14",
  "trained_at": "2026-12-14T00:00:00Z",
  "data_window": {"start": "...", "end": "..."},
  "rows": 0,
  "split": {"policy": "purged_walk_forward", "purge_seconds": 180, "embargo_seconds": 0},
  "calibration": "isotonic",
  "promotion_scope": "paper",
  "metrics": {}
}
```

`engine_source` names the absorption record and date, not a live sync pin. The feature schema remains the hard gate.

---

## What the Model Predicts

Blitz removes horizon selection: every round is a one-minute contract. So a model is a **binary event filter**, not a direction or horizon router.

> Given this candidate event and its context, will a one-minute CALL/PUT at this payout win? Take it or skip it.

Both lanes expose the same contract. The event engine emits a `CandidateLedger` row per evaluated event; the cycle engine emits one row per streak/cycle candidate. In rule mode the decision rule decides; in trained mode a frozen package supplies the probability.

---

## Data Requirements

| Source | Role |
|---|---|
| Live ticks (bridge subscription) | **training corpus** |
| Broker history (`broker_seed`) | context, backfill, chart verification, bar-close evaluation |

A model that uses tick-profile features must be trained on ticks. Training on broker candles would either drop those features or force a degraded vector at inference.

**Historical ticks cannot be backfilled.** Collection is the bottleneck; see the [Dataset Store](../data/11_DATASET_STORE.md).

The cycle engine has a bars-only mode: 7-candle cycle and streak features need no ticks, and entry is at the next candle open. It is an evaluation mode, not the donor's measured-entry contract. See [Signal Engines](21_SIGNAL_ENGINES.md).

---

## Training Procedure (planned)

1. Export candidate rows: event context, feature vector, realized outcome, provenance.
2. Purged walk-forward: `purge_seconds` ≥ the expiry window; embargo optional.
3. Fit calibration on a slice disjoint from evaluation.
4. Record every parameter and the schema pins in the manifest.
5. Write the artifact under `data/signal_models/{asset}/{engine}/{version}/`.
6. Evaluate on the held-out slice only.

---

## Promotion

| Scope | Requirement |
|---|---|
| `paper` | artifact validates, manifest pins match |
| `demo` | paper parity measured over a meaningful sample |
| `live` | validation gate, kill switch, risk layer, explicit review |

No artifact is auto-promoted. A configured runtime path is a deliberate pin.

---

## Risks

- **Small n.** One asset, one-minute rounds, event triggers only — tens of rows per day. Purged walk-forward on a small sample is noisy.
- **OTC synthetic behaviour.** A model may learn the generator rather than a market.
- **Schema drift.** Any feature change invalidates artifacts; that is intentional.
- **Overfitting to a thin sample** is the default failure mode, not an unusual one.
- **A rule that looks plausible is not evidence.** The cycle rule report is a baseline, not a result.

---

## Related Documentation

- [Event Model Artifact](12_MODEL_SUITE.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [ML Pipeline](08_ML_PIPELINE.md)
- [Dataset Store](../data/11_DATASET_STORE.md)
- [Model Inputs](../data/09_MODEL_INPUTS.md)
- [Signal Engines](21_SIGNAL_ENGINES.md)

---

*Last updated: 2026-12-14*
