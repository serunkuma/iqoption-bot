# manual

Offline manual walk and decision tooling over the event-driven candidate
ledger, decision journal, and context cards. Read-only unless `replay --write`
is used; never opens the bridge or places orders.

```powershell
# inspect one candidate card
.\.venv\Scripts\python.exe -m tools manual inspect --run latest --candidate 20

# walk candidates in a session window (local schedule time)
.\.venv\Scripts\python.exe -m tools manual walk --run latest --asset US2000_N --from "10:46" --to "11:30" --reveal

# only admitted candidates, JSON output
.\.venv\Scripts\python.exe -m tools manual walk --run latest --admitted --json

# aggregate card labels vs 60s labels
.\.venv\Scripts\python.exe -m tools manual summary --run latest

# decision journal summary, reason codes, and outcome stats
.\.venv\Scripts\python.exe -m tools manual journal --run latest --format md
.\.venv\Scripts\python.exe -m tools manual journal --run latest --reason-codes --json

# manual vs model agreement matrix
.\.venv\Scripts\python.exe -m tools manual compare --run latest --model v4 --threshold 0.5376

# interactive replay: labels stay hidden until you record take/skip/watch
.\.venv\Scripts\python.exe -m tools manual replay --run latest --asset US2000_N --limit 20
.\.venv\Scripts\python.exe -m tools manual replay --run latest --asset US2000_N --write

# fixed/dynamic backtest over decision journal or admitted candidates
.\.venv\Scripts\python.exe -m tools manual backtest --run latest --asset US2000_N --stake-mode fixed
.\.venv\Scripts\python.exe -m tools manual backtest --run latest --asset US2000_N --stake-mode dynamic --json

# export learning-loop dataset joining decision journal + context card + label
.\.venv\Scripts\python.exe -m tools manual dataset --run latest --output data\event_datasets\manual\latest.jsonl

# search conservative/balanced/aggressive manual profiles (discovery fit, holdout/live reported)
.\.venv\Scripts\python.exe -m tools manual search-profiles --asset XAUUSD_op
.\.venv\Scripts\python.exe -m tools manual offline-backtest --asset XAUUSD_op

# derive pinned trained risk profiles for every asset
.\.venv\Scripts\python.exe -m tools manual fit-trained-risk --payout 0.86

# backtest one saved profile and print JSON
.\.venv\Scripts\python.exe -m tools manual offline-backtest --asset XAUUSD_op --profile balanced --json
```

`search-profiles` (and the legacy `fit-profiles` alias) reads a split-tagged
discovery parquet (`data/playbooks/v1/discovery/{asset}.parquet`), fits model
variants on discovery only, searches condition action thresholds, probability
floors, context gates, cooldowns, and condition-risk budgets, selects
conservative/balanced/aggressive profiles, and writes JSON/Markdown reports
under `data/analysis/manual/{asset}/`. It writes
`config/manual/{asset}/{conservative,balanced,aggressive}.json` unless
`--no-write` is passed; the account pins one chosen profile statically in
`signal_sets.manual.profiles.<symbol>` (currently `balanced.json`). These
profile files predate the v2 hard cut; their old four-band tables are ignored
by runtime and profiles must be recreated on the v2 scorecard/table before use.
`offline-backtest` re-loads the pinned profile through the same validation path
as runtime and reports discovery, holdout, and live-validation stats (trades,
win rate, EV, Wilson CI, drawdown, losing streak, reliability, per-condition
actions). Neither command opens the bridge or places orders.

`fit-trained-risk` derives pinned `config/risk/{asset}/risk-v1.json`
condition-risk profiles for trained lanes from each asset's discovery
candidate outcomes and writes `data/analysis/manual/trained_risk/risk_profiles.{json,md}`.
Trained `cautious` floors use probability + expected value. Trained signal
sets must pin `risk_profiles.<symbol>`; missing/invalid profiles fail startup.
The legacy non-package trained inference path fails closed when a pinned risk
profile is present.

A candidate without a `context_card` (a run created before ledger schema 2) is
reported as a legacy row rather than failing the tool.

## Decision journal

Runtime runs write `data/decisions/{source}/{run_id}/decisions.jsonl` and
`labels.jsonl`. Replay decisions written with `--write` go to
`data/decisions/replay/{run_id}/decisions.jsonl` using the same
`DecisionJournal` schema, including `candidate_id`, `probability_band`, and a matching `labels.jsonl`;
journal/compare/backtest/dataset merge replay rows with the run's auto rows.
Each row includes action, canonical reason codes, primary reason, scores,
probability band, manual probability, playbook/model opinions, active profile, policy
hashes, candidate rank, `clear_winner`, and `signal_conflict`. Decision rows
from runtime now carry the ledger `candidate_id`, and labels carry it too.

Reason codes live in `engines/events/reason_codes.py`; see
[`docs/system/23_MANUAL_MODE_AND_DECISION_JOURNAL.md`](../../docs/system/23_MANUAL_MODE_AND_DECISION_JOURNAL.md).

## Replay input

At the `decision>` prompt enter:

```text
take location,no_trigger score=12 prob=0.61
skip against_trend score=8 prob=0.54
watch context_mismatch
q
```

The candidate's 60s label/broker outcome is printed immediately after the input.
