# ML Pipeline

Status: Current

> IQ trains its own models on its own tick data. The capture, dataset, training, and evaluation commands exist and are runnable end to end; no artifact has yet cleared the [validation gate](09_MODEL_VALIDATION.md) on held-out live ticks.

### V5 trained-mode wiring (2026-12-17)

The v5 trained path is wired with a fixture package; v4 remains supported as
legacy and manual mode is unchanged:

- `tools signal dataset --engine event_driven --asset <asset> --feature-schema v5`
  writes v5 dataset schema 8 rows (one per candidate family) carrying the
  canonical `v5.0.0` 180-feature causal mapping and forward 60s labels.
- `tools signal train --engine event_driven --asset <asset> --dataset <v5.jsonl> --output data\models\event_v5 --version v5`
  detects schema 8 and trains the two-model schema 8 package (directional
  logistic + out-of-fold filter/critic logistic with calibration/threshold).
- `tools signal evaluate` supports schema 8 packages and `tools signal inspect`
  prints their metadata; manifests remain `promotion_scope: paper` by default.
- Runtime keeps `mode: trained` and dispatches artifact schema 8 to
  `TrainedPackageEngineV5`; v4 schema 5/6/7 still load through the v4 engine.
- `tests/fixtures/v5_fixture_*` contains synthetic non-evidence wiring fixtures;
  never promote the fixture model. Local sandbox verification uses
  `runner.py check v5_fixture --test --lane-set trading3` and replay with
  `--signal-only`/paper.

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

The active US 2000 dataset uses the synthetic tick corpus built from the stored
5s bars (`tools history_data synthesize-ticks`, `provenance=synthetic_5s`,
tick grid). A live tick corpus can be used instead with `--ticks`. Synthetic rows
are structure, not tick observation.

Training writes the artifact under `data/models/event_us2000/{asset}/{version}/`
and a manifest at `data/models/{asset}/{version}.json`. The manifest names the
asset, the artifact directory, the feature-schema version, the payout, the
observation grid, and `promotion_scope: paper`. A lane in trained mode resolves
that manifest and fails closed on an asset, scope, or artifact mismatch. Artifact
schema 6 also pins `candidate_policy`; `--candidate-policy edge_rotation` (the
default) serves rotation on events 1, 4, 5 only, while schema 5 packages
(`v0`-`v2`) keep the legacy `full` policy.

US 2000 (Dec 7-11 2026, 81,900 5s bars): v0 used ohlc4 and a dead band
(323 admitted, 53.87% on Dec 11). v1 used `close-5s-v1`, event schema 6.0.0
without hour features, filter schema 3.0.0 without proxies, a directional model
trained on win-of-rule-direction, and a calibrated filter with an EV threshold
and 120s signal cooldown; holdout 654 placed (30.1/h), 50.46% win, EV -0.061.
v2 on synthetic ticks, full candidate universe: 812 placed at 37.4/h, 52.59% win,
EV -0.022. v3 (`edge_rotation`, rotation events 1/4/5 only): baseline 627 placed
at 28.9/h, 58.21% win (CI 54.31-62.01), EV +0.083, +$51.90 at $1 on Dec 11; its
time-ordered validation folds were 56.32%. With the active `reentry_chain:
chainG`: 508 placed at 23.4/h, 60.63% win (CI 56.32-64.78), EV +0.128, +$64.88
at $1, max losing streak 6. Backtest artifacts and the chain grid are under
`data/event_datasets/US2000_N/v3_edge_rotation/`. All of these are synthetic
dataset measurements, not live-tick results.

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
