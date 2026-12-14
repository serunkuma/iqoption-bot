# ML Pipeline

Status: Current

> IQ trains its own models on its own tick data. The capture, dataset, training, and evaluation commands exist and are runnable end to end; no artifact has yet cleared the [validation gate](09_MODEL_VALIDATION.md) on held-out live ticks.

---

## Commands

```powershell
# 1. build a dataset from the live tick corpus
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset BCHUSD_otc --ticks data\ticks\BCHUSD_otc\2026-12-14.csv

# 2. train the two-model event package at the configured payout
.\.venv\Scripts\python.exe -m tools signal train --engine event_driven --asset BCHUSD_otc --dataset data\event_datasets\BCHUSD_otc\event.jsonl --output data\models\event --version v1

# 3. score the frozen package on a dataset (not a live result)
.\.venv\Scripts\python.exe -m tools signal evaluate --package data\models\event\BCHUSD_otc\v1 --dataset data\event_datasets\BCHUSD_otc\event.jsonl --payout 0.86

# 4. inspect the trained metadata
.\.venv\Scripts\python.exe -m tools signal inspect --package data\models\event\BCHUSD_otc\v1
```

Training writes the artifact under `data/models/event/{asset}/{version}/` and a
manifest at `data/models/{asset}/{version}.json`. The manifest names the asset,
the artifact directory, the feature-schema version, the payout, and
`promotion_scope: paper`. A lane in trained mode resolves that manifest and
fails closed on an asset, scope, or artifact mismatch.

The cycle engine uses the same four commands against the broker candle corpus
(`--engine cycle_driven`, `tools signal report` for the rule baseline). Cycle
metadata now records its asset identity, so a package trained for one instrument
cannot be loaded for another by accident.

---

## Principle

> IQ Option Bot is not Pocket Auto v3. Pocket Auto v3 solved features, signals, and training for a different broker; we borrow the concepts.

Consequences:

- No donor artifacts are imported or transferred.
- The training corpus is IQ-collected ticks, not broker candles.
- IQ owns labels, splits, calibration, artifacts, and promotion. Feature extraction is computed by the absorbed engines under a pinned schema - it is not reimplemented.

See [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md).

---

## What the Model Does

Blitz fixes the expiry at `created + expiration_size`, so there is no horizon to select. The learning problem is a **binary event filter**:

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
| Tick collection | accepted live ticks | `data/ticks/{asset}/{day}.csv` | implemented |
| Event dataset | tick corpus | `data/event_datasets/{asset}/event.jsonl` | implemented |
| Feature build | candidate rows | pinned vector (`5.0.0`) | implemented |
| Labeling | expiry boundary + exit tick | `win`/`loss`/`draw`/`excluded` | implemented |
| Split | time-ordered rows | purged outer folds | implemented |
| Fit + calibrate | training folds | directional + filter models | implemented |
| Evaluate | held-out slice | per-fold and pooled metrics | implemented |
| Artifact + manifest | model + metadata | `data/models/...` + manifest | implemented, paper scope only |

---

## Features

Features are computed by the absorbed engines under `engines/`. The artifact pins the `feature_schema` version, so a schema change invalidates the artifact.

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

The baseline is the unconditional 60-second up rate on the same sessions, plus the payout gate `1 / (1 + 0.86) = 53.76%`. A model that cannot beat both on held-out sessions is not worth shipping.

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
