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

# preflight, discovery-only search, and read-only holdout/live validation for one asset
.\.venv\Scripts\python.exe -m tools manual check-search --asset XAUUSD_op
.\.venv\Scripts\python.exe -m tools manual search-profiles --asset XAUUSD_op
.\.venv\Scripts\python.exe -m tools manual validate-profiles --asset XAUUSD_op
```

`check-search` is the read-only preflight. `search-profiles` reads only
discovery rows from a split-tagged parquet
(`data/playbooks/v1/discovery/{asset}.parquet`) and the asset's frozen
`config/manual/{asset}/search-policy.json`, fits the profile-local `calibration`
block on day-blocked OOF discovery (Beta-Binomial/PAVA `probabilities_by_total`
plus stability-gated stable family offsets; `family_offset_mode: stable`), then
searches condition actions, context gates, cooldowns, and risk budgets against
the fixed canonical break-even 8-band ladder under policy constraints. Active
hours come from schedule-aware coverage: source synthetic tick corpus for
discovery/holdout and asset tick store for live validation; an hour counts only
if scheduled-open with at least one tick. It writes
`data/analysis/manual/{asset}/profile_search.{json,md}` and writes
`config/manual/{asset}/{conservative,balanced,aggressive}.json` only for
feasible tiers; it never edits `settings.json`. Profile `edge_low_1` is never
below break-even. Preflight gates on the calibration audit: final table max >=
break-even, OOF high-tail support >=30 decided rows across >=2 days, realized
OOF high-tail win rate >= break-even, and stable offsets. Preflight currently
passes for all five assets. Discovery search wrote `aggressive` for
XAUUSD_op/US2000_N/USSPX500_N/USOUSD_op, `balanced` for
XAUUSD_op/USSPX500_N/USOUSD_op, no conservative tier, and no DXY tier (no
candidate met hard discovery constraints). `validate-profiles` loads frozen
profiles without mutating them and evaluates holdout/live once (live
report-only with a <30 decided-trade warning). Synthetic holdout and tiny live
samples are pre-screen only; no profile is pinned or promoted. None of these
commands opens the bridge or places orders.

Trained condition-risk profiles (`config/risk/{asset}/risk-v1.json`) are pinned
in the trained signal sets. Their discovery-derived v1 profiles remain pinned
until refined with out-of-sample v5 package decisions at promotion time; the
legacy offline fit and backtest commands have been removed.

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
