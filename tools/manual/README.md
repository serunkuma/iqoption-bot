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

# preflight, search, and read-only holdout/live validation for one asset
.\.venv\Scripts\python.exe -m tools manual check-search --asset XAUUSD_op
.\.venv\Scripts\python.exe -m tools manual search-profiles --asset XAUUSD_op
.\.venv\Scripts\python.exe -m tools manual validate-profiles --asset XAUUSD_op
.\.venv\Scripts\python.exe -m tools manual offline-backtest --asset XAUUSD_op

# derive pinned trained risk profiles for every asset
.\.venv\Scripts\python.exe -m tools manual fit-trained-risk --payout 0.86

# backtest one saved profile and print JSON
.\.venv\Scripts\python.exe -m tools manual offline-backtest --asset XAUUSD_op --profile balanced --json
```

`search-profiles` reads only discovery rows from a split-tagged parquet
(`data/playbooks/v1/discovery/{asset}.parquet`), loads
`config/manual/{asset}/search-policy.json`, fits an asset-specific profile
`calibration` block on day-blocked OOF discovery (Beta-Binomial/PAVA
`probabilities_by_total` plus optional per-family integer offsets `-3..+3`
with support 200 rows / 3 days / 0.001 Brier gain), then searches condition
actions, context gates, cooldowns, and risk budgets against the fixed canonical
break-even 8-band ladder under policy constraints. Active hours come from
schedule-aware coverage: source synthetic tick corpus for discovery/holdout and
asset tick store for live validation; an hour counts only if scheduled-open with
at least one tick. It writes `data/analysis/manual/{asset}/profile_search.{json,md}`
and writes `config/manual/{asset}/{conservative,balanced,aggressive}.json` only
for feasible tiers; it never edits `settings.json`. Profile `edge_low_1` is
never below break-even. `check-search` is the read-only preflight; current
preflight is ready for all five assets, with DXY/US2000_N discovery OOF rows
above break-even and XAUUSD_op/USSPX500_N/USOUSD_op zero. No new five-asset
search has been run yet. `validate-profiles` loads frozen profiles without
mutating them and evaluates holdout/live once (live report-only with a <30
decided-trade warning). `offline-backtest` handles v2 profile calibration and
legacy weights/curve profiles. None of these commands opens the bridge or
places orders.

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
