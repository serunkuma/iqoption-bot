# IQ Model Ownership

Status: Planning

> IQ Option Bot trains its own models on its own data. This document defines what IQ owns, how an artifact is versioned, and the contract that prevents train/serve skew.

---

## Why IQ Owns Training

Pocket Auto v3 trained on a different broker's data. IQ's tick stream has different cadence, different gaps, and a synthetic OTC instrument. A model trained elsewhere would be a model for a different market.

So IQ owns the lifecycle it needs: **labels, splits, calibration, artifacts, and promotion.** Feature construction is a concept IQ reuses from the vendored engine; it is pinned by version, never reimplemented.

---

## What IQ Owns

| Item | Version identifier | Notes |
|---|---|---|
| Feature extraction | pinned vendored `feature_schema` version | via a read-only adapter into `pocket_core` |
| Label definition | `iq-labels-v1` | event outcome at Blitz expiry |
| Split policy | recorded in manifest | purged walk-forward, embargo |
| Calibration | recorded in manifest | isotonic or Platt |
| Artifact format | `iq-artifact-v1` | joblib + JSON manifest |
| Promotion gate | [Model Validation](09_MODEL_VALIDATION.md) | paper → demo |

IQ does **not** own the vendored engine. Feature construction stays in `pocket_core/`, which is read-only; IQ calls it and pins its version.

---

## The Anti-Skew Contract

> An artifact manifest pins the vendored engine commit **and** the feature-schema version. If either changes, the artifact is invalid and the lane fails closed.

This is the single most important rule here. A feature change that silently ships with an old model produces confident nonsense.

```json
{
  "format": "iq-artifact-v1",
  "asset": "BTCUSD_otc",
  "label_version": "iq-labels-v1",
  "feature_schema": "5.0.0",
  "filter_schema": "1.0.0",
  "vendored_engine_commit": "<sha>",
  "trained_at": "2026-12-12T00:00:00Z",
  "data_window": {"start": "...", "end": "..."},
  "rows": 0,
  "split": {"policy": "purged_walk_forward", "purge_seconds": 180, "embargo_seconds": 0},
  "calibration": "isotonic",
  "promotion_scope": "paper",
  "metrics": {}
}
```

---

## What the Model Predicts

Blitz removes horizon selection: every round is the next minute boundary. So the model is a **binary event filter**, not a direction or horizon router.

> Given this candidate event and its context, will a one-minute CALL/PUT at this payout win? Take it or skip it.

This maps onto the vendored engine's existing outputs: `CandidateLedger` rows, `GhostTrade`, and the chain memory counters. The chain memory is the online baseline to beat.

---

## Data Requirements

| Source | Role |
|---|---|
| Live ticks (receiver) | **training corpus** |
| Broker history (`broker_seed`) | context, backfill, chart verification, entry-timing checks |

A model that uses tick-profile features must be trained on ticks. Training on broker candles would either drop those features or force a degraded vector at inference. Since tick ingress is this repository's unique capability, discarding it defeats the purpose.

**Historical ticks cannot be backfilled.** Collection is the bottleneck; see the [Dataset Store](../data/11_DATASET_STORE.md).

---

## Training Procedure (planned)

1. Export candidate rows: event context, feature vector, realized outcome, provenance.
2. Purged walk-forward: `purge_seconds` ≥ the expiry window; embargo optional.
3. Fit calibration on a slice disjoint from evaluation.
4. Record every parameter and the schema pins in the manifest.
5. Write the artifact under `data/signal_models/{asset}/{version}/`.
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
- **Schema drift.** Any vendored-engine refresh invalidates artifacts; that is intentional.
- **Overfitting to a thin sample** is the default failure mode, not an unusual one.

---

## Related Documentation

- [Event Model Artifact](12_MODEL_SUITE.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [ML Pipeline](08_ML_PIPELINE.md)
- [Dataset Store](../data/11_DATASET_STORE.md)
- [Model Inputs](../data/09_MODEL_INPUTS.md)

---

*Last updated: 2026-12-12*
