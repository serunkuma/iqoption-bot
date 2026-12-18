# tools signal

Bars-only signal research over the stored candle corpus.

Status: Current

Tools read `settings.json` (no account, no `--settings` flag). Signal sets live inline in schema 5 `settings.json`; cycle rule/calibration files are optional, not shipped.

```powershell
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N --feature-schema v5
.\.venv\Scripts\python.exe -m tools signal train --engine event_driven --asset US2000_N --dataset <v5-dataset.jsonl> --output data\models\event_v5 --version v5
.\.venv\Scripts\python.exe -m tools signal evaluate --package <package> --dataset <dataset> --asset US2000_N --payout 0.86
.\.venv\Scripts\python.exe -m tools signal tier-profiles --package data\models\DOTUSD_OTC\v5.json --dataset data\event_datasets\DOTUSD_OTC\v5.jsonl --base-risk config\risk\DOTUSD_OTC\risk-v1.json --write
```

`tier-profiles` builds conservative/balanced/aggressive trained risk profiles
(admission floor/EV, condition-risk envelope, signal cooldown) without
retraining or duplicating the package. It is dry-run unless `--write` is
passed; generated profiles go to `config/risk/<asset>/<tier>.json`.

Event datasets default to the legacy v4 schema; `--feature-schema v5` writes
v5 dataset schema 8 rows with the canonical `v5.0.0` feature mapping. Training
detects schema 8 automatically and emits a two-model schema 8 package
(directional + out-of-fold filter/critic) with a paper-scope manifest.
`tests/fixtures/v5_fixture_*` is synthetic non-evidence wiring data only.

## What it does

1. Reads `data/history/assets/{asset}/candles-{size}s.csv`.
2. Splits on gaps and UTC-day boundaries.
3. Builds non-overlapping bar-close samples: eight completed candles, entry at
   the next open, label at that candle's close.
4. Applies the cycle rule gate with the same `decide` function the runtime uses.
5. Prints candidates, selected rows, win rate with a Wilson interval, EV at the
   payout, positive sessions, and the per-day breakdown.

## What it does not do

- No model is loaded or trained in the bars-only cycle report path; event
  `dataset`/`train`/`evaluate` cover trained packages.
- No intra-minute ticks are used by the bars-only report; C8 measured entries need the live tick path.
- Settlement is a bar-close proxy, not a tick observation.
- A passing point estimate is not a passing gate. See
  [Model Validation](../../docs/system/09_MODEL_VALIDATION.md).

## Related

- [Signal Engines](../../docs/system/21_SIGNAL_ENGINES.md)
- [Dataset Store](../../docs/data/11_DATASET_STORE.md)
