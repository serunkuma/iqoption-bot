# tools signal

Bars-only signal research over the stored candle corpus.

Status: Current

Tools read `settings.json` (no account, no `--settings` flag). Signal sets live inline in schema 5 `settings.json`; cycle rule/calibration files are optional, not shipped.

```powershell
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N
.\.venv\Scripts\python.exe -m tools signal evaluate --package <package> --dataset <dataset> --asset US2000_N --payout 0.86
```

## What it does

1. Reads `data/history/assets/{asset}/candles-{size}s.csv`.
2. Splits on gaps and UTC-day boundaries.
3. Builds non-overlapping bar-close samples: eight completed candles, entry at
   the next open, label at that candle's close.
4. Applies the cycle rule gate with the same `decide` function the runtime uses.
5. Prints candidates, selected rows, win rate with a Wilson interval, EV at the
   payout, positive sessions, and the per-day breakdown.

## What it does not do

- No model is loaded or trained.
- No intra-minute ticks are used; C8 measured entries need the live tick path.
- Settlement is a bar-close proxy, not a tick observation.
- A passing point estimate is not a passing gate. See
  [Model Validation](../../docs/system/09_MODEL_VALIDATION.md).

## Related

- [Signal Engines](../../docs/system/21_SIGNAL_ENGINES.md)
- [Dataset Store](../../docs/data/11_DATASET_STORE.md)
