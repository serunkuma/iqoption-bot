# ML Pipeline

Status: Planning

> IQ trains its own models on its own tick data. Nothing in this document is implemented yet; the runnable lane currently uses a trained-mode event package that predates this plan.

---

## Principle

> IQ Option Bot is not Pocket Auto v3. Pocket Auto v3 solved features, signals, and training for a different broker; we borrow the concepts.

Consequences:

- No donor artifacts are imported or transferred.
- The training corpus is IQ-collected ticks, not broker candles.
- IQ owns labels, splits, calibration, artifacts, and promotion. Feature extraction is **reused** from the vendored engine and pinned by version — it is not reimplemented.

See [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md).

---

## What the Model Does

Blitz fixes the expiry at the next minute boundary, so there is no horizon to select. The learning problem is a **binary event filter**:

```text
input : candidate event + context (pinned feature vector)
output: probability that a 1-minute CALL/PUT wins at this payout
use   : take the event, or skip it
```

This replaces the removed design of four horizon classifiers plus an EV router.

---

## Pipeline Stages

| Stage | Input | Output | Status |
|---|---|---|---|
| Tick collection | receiver frames | `data/dataset/ticks` | planned (B1) |
| Candidate export | ledger + ticks | `data/dataset/candidates` | planned (B2) |
| Feature build | candidate rows | pinned vector | planned (B3) |
| Labeling | expiry boundary + exit tick | `win`/`loss`/`draw`/`excluded` | planned (B3) |
| Split | time-ordered rows | purged folds | planned (B3) |
| Fit + calibrate | training folds | calibrated model | planned (B4) |
| Evaluate | held-out slice | metrics + reliability | planned (B4) |
| Artifact | model + manifest | `iq-artifact-v1` | planned (B4) |

---

## Features

Features are computed by the vendored engine, not reimplemented in IQ. The artifact pins the vendored `feature_schema` version, so a schema change invalidates the artifact.

IQ must not reimplement a feature to "match" inference. Two implementations of one feature is the classic train/serve skew.

See [Model Inputs](../data/09_MODEL_INPUTS.md).

---

## Labels

A label is the realized outcome of one candidate event at the Blitz expiry:

| Label | Meaning |
|---|---|
| `win` | Direction correct at the expiry boundary |
| `loss` | Direction incorrect |
| `draw` | Exit price equals entry price; non-directional |
| `excluded` | No valid exit tick; not a loss |

`excluded` and `draw` never become a direction.

See [Labels, Payouts, and EV](../data/06_LABELS_PAYOUTS_AND_EV.md).

---

## Splitting

- Chronological, never random.
- Purge at least the expiry window between train and test.
- Optional embargo.
- Calibrator fitted on a slice disjoint from evaluation.

---

## Evaluation

Report per fold and in aggregate:

| Metric | Why |
|---|---|
| Win rate vs breakeven `1/(1+payout)` | The only profitability test |
| Brier score | Calibration quality |
| Reliability table | Whether stated probabilities are real |
| Row counts per fold | Exposes thin folds |
| Payout at entry | EV depends on the quoted payout, not an assumed one |

AUC and accuracy are diagnostics, never evidence of profitability.

---

## Baseline To Beat

The vendored chain memory already tracks adaptive counts (`live_n`, `live_wins`) with shrinkage. A model that cannot beat that simple baseline is not worth shipping.

---

## Risks

- **Small n.** Event-triggered rows on one asset are tens per day.
- **OTC behaviour.** Synthetic pricing may not generalize.
- **Thin folds.** Purged walk-forward on a small sample is noisy.
- **Leakage.** Any feature using data after the event time invalidates the model.

---

## Related Documentation

- [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md)
- [Event Model Artifact](12_MODEL_SUITE.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [Dataset Store](../data/11_DATASET_STORE.md)
- [Labels, Payouts, and EV](../data/06_LABELS_PAYOUTS_AND_EV.md)

---

*Last updated: 2026-12-12*
