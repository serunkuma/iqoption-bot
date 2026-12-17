# eval_trade

Reconstruct one recorded trade or candidate from **asset + time**. Read-only and
offline: it reads run journals, candidate ledgers, tick stores, and model
artifacts; it never opens the bridge or contacts the broker.

```powershell
# trade at 10:56 local (asset schedule timezone, UTC+03:00 for US 2000)
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56"

# time-only: uses the latest date with a matching trade
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "10:56"

# candidate ledger row, even when it was not traded
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:52:02" --candidate

# structured output and saved reports under data/research/trades
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --json
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --write

# historical analog comparison (in-sample / holdout / live eval artifacts)
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --compare
```

What the card includes:

- resolution engine (manual vs trained, decision source, signal set) and
  verdict (side, stake, entry/exit, expiry move, outcome, P&L; manual
  probability/band/score or trained directional/filter probabilities and
  threshold)
- **180s tick walk** summary before the trigger
- context card and signal receipt, levels, chain state, condition risk and
  risk-engine decision
- generic `model_receipt` (model id/version/generation, target, probability,
  feature schema, calibration, threshold, attribution) for trained packages
- decision journal row (manual or trained): action, primary/reason codes,
  engine mode/source, probability band, score, profile, playbook and condition
- logistic feature attribution for trained packages (v4 and v5) when artifacts
  load; manual mode explains that attribution is not applicable
- execution audit (fill vs signal, broker duration, settlement, journal matches)
- tick reconstruction (MFE/MAE, ticks above/below entry, key ticks, post-expiry)
- 1m bars, trend horizons, session hour, schedule status
- same-trigger candidates, rejected opposite side, hypothetical outcomes
- optional historical analogs and evidence file paths (including decision
  journal/labels and package metadata)

See the [V5 Trained Mode Operator Manual](../../docs/system/25_V5_TRAINED_MODE_OPERATOR_MANUAL.md)
for the full operator workflow and question-to-record map.

| Flag | Meaning |
|---|---|
| `--asset` | symbol, broker name (`US2000:N`), or active_id |
| `--time` | local naive time (asset schedule timezone), ISO with offset, or `HH:MM` |
| `--utc`, `--tz H` | override naive time interpretation |
| `--candidate` | reconstruct the candidate instead of requiring a broker trade |
| `--window` | match window seconds (default 60) |
| `--tick-walk-seconds` | tick walk lookback before trigger (default 180) |
| `--context-minutes` | trend lookback horizon (default 15) |
| `--post-seconds` | post-expiry tick window (default 300) |
| `--run`, `--mode`, `--trade-id` | narrow the search |
| `--compare`, `--no-history` | enable or skip historical analog scans |
| `--json`, `--md`, `--format` | output format |
| `--write`, `--output-dir` | write `.md` + `.json` under `data/research/trades` |

Single-trade outcomes are one sample; candidate-only outcomes are hypothetical
tick labels, not broker settlements. `eval_trade` reads the decision journal
from `storage.decision_root` (falling back to `{data_root}/decisions`) and
supports both manual and trained (schema 5/6/7 v4 and schema 8 v5) records.
