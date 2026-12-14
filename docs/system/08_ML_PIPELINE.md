# ML Pipeline

Status: Current

> IQ trains its own models on its own tick data. The capture, dataset, training, and evaluation commands exist and are runnable end to end; no artifact has yet cleared the [validation gate](09_MODEL_VALIDATION.md) on held-out live ticks.

---

## Commands

```powershell
# 1. build a dataset from the stored 5s bars (default for the configured asset)
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N

# 2. train the two-model event package at the configured payout
.\.venv\Scripts\python.exe -m tools signal train --engine event_driven --asset US2000_N --dataset data\event_datasets\US2000_N\event.jsonl --output data\models\event_us2000 --version v1

# 3. score the frozen package on a dataset (not a live result)
.\.venv\Scripts\python.exe -m tools signal evaluate --package data\models\event_us2000\US2000_N\v1 --dataset data\event_datasets\US2000_N\event.jsonl --asset US2000_N --payout 0.86

# 4. inspect the trained metadata
.\.venv\Scripts\python.exe -m tools signal inspect --package data\models\event_us2000\US2000_N\v1
```

The dataset route reads `candles-{size}s.csv` by default (`--bar-size 5`) and
expands each bar to four observations at 0/25/50/75% of its width
(`close-5s-v1`, one observation per bar close). A live tick corpus can be used instead with `--ticks`. The
dataset records `provenance.source=broker_5s` and `observation_grid`; it is
structure, not tick observation.

Training writes the artifact under `data/models/event_us2000/{asset}/{version}/`
and a manifest at `data/models/{asset}/{version}.json`. The manifest names the
asset, the artifact directory, the feature-schema version, the payout, the
observation grid, and `promotion_scope: paper`. A lane in trained mode resolves
that manifest and fails closed on an asset, scope, or artifact mismatch.

First run on US 2000 (Dec 7-11 2026, 81,900 5s bars): v0 used ohlc4 and a dead band
(323 admitted, 53.87% on Dec 11). v1 uses `close-5s-v1`, event schema 6.0.0
without hour features, filter schema 3.0.0 without proxies, a directional model
trained on win-of-rule-direction, and a calibrated filter with an EV threshold
and 120s signal cooldown. Holdout Dec 11 with placement simulation: 654 placed
(30.1/h), 50.46% win rate, CI [46.64%, 54.28%], EV -0.061. Frequency target met;
no demonstrated edge. v2 on synthetic ticks: 812 placed at 37.4/h, 52.59% win, EV -0.022.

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
| Feature build | candidate rows | pinned vector (`6.0.0`) | implemented |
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
