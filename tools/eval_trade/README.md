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

- verdict (side, stake, entry/exit, expiry move, outcome, P&L, model confidence)
- **180s tick walk** summary before the trigger
- signal receipt, levels, chain state, and logistic feature attribution
- execution audit (fill vs signal, broker duration, settlement, journal matches)
- tick reconstruction (MFE/MAE, ticks above/below entry, key ticks, post-expiry)
- 1m bars, trend horizons, session hour, schedule status
- same-trigger candidates, rejected opposite side, hypothetical outcomes
- optional historical analogs and evidence file paths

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
tick labels, not broker settlements.
