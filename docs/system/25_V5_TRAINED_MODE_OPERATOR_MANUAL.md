# V5 Trained Mode Operator Manual

Status: Current

> How v5 trained mode works end to end, where every decision and trade record
> lives, and how to use `tools eval_trade` to answer trade-review questions.
> This manual covers both `manual` and `trained` (v4/v5) modes. The checked-in
> v5 fixture is synthetic non-evidence wiring data; no per-asset v5 package has
> been trained or promoted yet.

---

## 1. What v5 trained mode is

V5 trained mode is the automated version of the manual decision layer. Both
modes share the same event engine and candidate universe; they differ in how a
candidate is scored and admitted.

```text
IQ Option page
  -> extension -> bridge daemon -> TickFeed
  -> DataEngine: ticks -> candles -> MarketSnapshot
  -> TriggerEngine: event detector (events 1..5)
     -> candidate families (rotation / continuation, rule-chosen CALL/PUT)
     -> context card (schema 1.1.0)
     -> mode branch
          manual:  pinned profile -> scorecard/calibration -> playbook matcher
          trained: v5 features (180) -> directional model -> filter/critic model
                   -> calibrated probability + package threshold/EV
                   -> optional tier admission floor/EV + condition risk + cooldown
     -> shared gates: condition risk, context gate, playbook shadow/enforce,
                      canonical 8-band admission, cooldown / open / reentry,
                      candidate competition (clear winner gap >= 2 points)
     -> RiskEngine (fixed / martingale / dynamic; cautious = fixed only)
     -> Paper / Demo / Live / SignalOnly execution
     -> journals, candidate ledger, decision ledger, labels, reports
```

`mode` is selected per account through `signal_sets.<name>.mode`:
`manual` or `trained`. V5 packages use **artifact schema 8**; v4 packages use
schema 5/6/7. The runtime dispatches by package schema while keeping
`mode: trained`, so manual mode is not affected by trained package changes.
Settings and calibration are static for a run; there is no mid-run profile or
package switch.

### The two v5 models

- **Directional model** — predicts `P(rule-chosen candidate side wins 60s)`
  from the canonical v5 feature vector. It scores the candidate; it does not
  choose CALL/PUT (candidate direction remains the rule:
  reading + event direction + price versus `poc_3`).
- **Filter/critic model** — consumes the selected v5 features plus the
  directional model's out-of-fold probability and margin, then outputs a raw
  score calibrated to a 60-second win probability. Admission compares that
  calibrated probability to the package threshold / EV rule.

Training uses chronological, purged splits. The filter/critic is fitted on
out-of-fold directional outputs so it does not learn from overconfident
in-sample directional predictions.

### Manual mode in one paragraph

Manual mode uses the same detected events and candidate readings. For each
candidate it builds the context card, evaluates the neutral v2 playbook
matcher, computes the manual probability from the pinned profile's calibration
table (scorecard axis points -> profile family offset -> profile
`probabilities_by_total`) and gates admission with the profile's canonical
8-band table, condition-risk envelope, context gate, cooldown/open/reentry
rules and candidate competition. There is no router, auto-switch, or mid-run
profile change. The decision journal records every candidate, admitted or not.

---

## 2. V5 feature registry (`v5.0.0`)

The canonical registry lives in
`engines/signal/event_driven/v5_features.py` and has 180 features in six
blocks:

| Block | Contents |
|---|---|
| 1. Identity | Event id one-hot (1–5), reading one-hot, side one-hot, trigger-level one-hot |
| 2. Event/auction geometry | `EventFeatureBuilder` features (zone/distances, ROC/acceleration, value overlap, POC migration, acceptance time, range, ATR%, optional hour control) plus missing indicators for optional features |
| 3. Pre-trigger path | Five-tick pre-trigger path features (path schema `7.0.0`) and path availability |
| 4. Context card | Location position categories, auction-state label one-hot, structure/breakout/failed-breakout, one-hour readiness/direction, volatility state + recent range ratio, session availability/open/entry/phase and minutes since open/to close |
| 5. 180s tick walk | Walk availability, tick count/density/coverage, net move ATR3/ATR7, range position, trend persistence, final 30s impulse, MFE/MAE, side alignment flags, and direction-aware evidence (`walk_alignment`, `walk_persistence`, `walk_footprint`) |
| 6. Playbook/scorecard structural | Matched/primary playbook family one-hots (ten families), scorecard axis points and total, veto count, decision one-hot |

Deliberate exclusions: manual/model opinions, manual profile probabilities and
family offsets, labels, future ticks, and outcomes. Playbook structural
features are computed from the neutral hash-pinned v2 bundle and matcher
policy independently of runtime `shadow`/`enforce` mode and independently of
model probability, so they are causal and reproducible.

Missing numeric values stay `None` in the dataset/ledger; training fits
medians on discovery data and package metadata stores them. Serving applies the
same medians. Missing categorical states use explicit `unclear` / unknown
one-hot values. Values are quantized to 10 decimal places and canonically
serialized, making offline replay and live serving feature vectors
byte-identical for the same trigger inputs.

### V5 dataset and package artifacts

- Dataset schema `8` (`v5_dataset.py`): one row per candidate family with
  `v5_features`, forward 60s label deltas/timestamps, outcome (`win`/`loss`/
  `draw`), provenance, and playbook-context hashes.
- Package artifact schema `8` (`v5_package.py` / `v5_training.py`): metadata
  pins ordered `feature_names` (a subset of the canonical registry), medians,
  directional and filter model files/hashes, calibration `x/y` points and
  method, threshold, payout rate, candidate policy (`full`, ten families),
  label rule, training counts, session list, playbook hashes, and promotion
  scope.
- Manifests live at `data/models/{asset}/{version}.json` and pin the artifact
  path, scope, version, feature schema and observation grid. Scope checks still
  fail closed: paper accounts require `promotion_scope: paper`; live requires
  `live`.

### Commands

```powershell
# build v5 candidate dataset (choose ticks or default bars)
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N --feature-schema v5

# train schema 8 package from the v5 dataset
.\.venv\Scripts\python.exe -m tools signal train --engine event_driven --asset US2000_N --dataset data\event_datasets\US2000_N\event_v5.jsonl --output data\models\event_v5 --version v5

# evaluate a frozen schema 8 package on a v5 dataset
.\.venv\Scripts\python.exe -m tools signal evaluate --package data\models\event_v5\US2000_N\v5 --dataset data\event_datasets\US2000_N\event_v5.jsonl --asset US2000_N --payout 0.86

# build conservative/balanced/aggressive trained tier risk profiles
.\.venv\Scripts\python.exe -m tools signal tier-profiles --package data\models\DOTUSD_OTC\v5.json --dataset data\event_datasets\DOTUSD_OTC\v5.jsonl --base-risk config\risk\DOTUSD_OTC\risk-v1.json --write
```

A trained tier profile changes only admission (`min_probability`,
`min_expected_value`), `condition_risk`, and `signal_cooldown_seconds`. It
leaves the package, canonical 8-band table, account stake mode, martingale
ladder, and position limits unchanged. Effective threshold is
`max(package filter threshold, admission.min_probability)`; a tier floor below
the payout break-even fails closed. Tiers are pinned per asset through
`signal_sets.<tiered>.risk_profiles` and are static for the run.
`runner.py check` shows `tier=`, `tier_profile=`, `admission_floor=`, and
`cooldown=`; the decision journal `profile` block and v5 `model_receipt` carry
the same identity.

The local untracked `settings.test.json` has a `trained_v5` signal set and a
`v5_fixture` demo account wired to synthetic fixture packages under
`tests/fixtures/v5_fixture_*`. Verification commands:

```powershell
.\.venv\Scripts\python.exe runner.py check v5_fixture --test --lane-set trading3
.\.venv\Scripts\python.exe runner.py replay v5_fixture --test --lane US2000_N --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\v5-paper-replay
.\.venv\Scripts\python.exe runner.py replay v5_fixture --test --lane US2000_N --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\v5-signal-replay --signal-only
```

Do not promote fixture packages; they exist only to prove wiring and journals.
Real per-asset v5 packages must pass the same out-of-sample validation and
promotion sequence described in
[`24_V5_MODEL_BUILD_PLAYBOOK.md`](24_V5_MODEL_BUILD_PLAYBOOK.md).

---

## 3. Where the records live

Everything below is local and gitignored unless noted.

| Artifact | Path | What it answers |
|---|---|---|
| Run metadata | `data/runs/{run_id}/run.json` | Account/signal set, settings snapshot/hash, package manifest/artifact/version/scope |
| Run events/log | `data/runs/{run_id}/events.jsonl`, `run.log` | Lifecycle, signals, orders, settlements, failures, recovery |
| Signals | `data/runs/{run_id}/signals.jsonl` | Every emitted `Signal` plus its full `context` snapshot (including `model_receipt` for v5) |
| Trades | `data/runs/{run_id}/trades.jsonl` | Open/settlement rows, broker/paper fields, `signal_context` (model receipt, risk decision, playbook decision, candidate id) |
| Run ticks | `data/runs/{run_id}/ticks.jsonl` | Ticks observed during that run (used for price reconstruction) |
| Candidate ledger | `data/event_ledger/{mode}/{run_id}/candidates.jsonl` (merged; working files under `lanes/{asset}/`) | Every evaluated candidate, including rejected ones: event/reading/direction, `v5_features`, `model_features`, `model_receipt`, `context_card`, `playbook_decision`, admission/reason, sequence, candidate id |
| Candidate labels | `data/event_ledger/{mode}/{run_id}/labels.jsonl` | Forward 60s labels for every candidate (including rejected/ghost candidates) |
| Decision journal | `data/decisions/{mode}/{run_id}/decisions.jsonl` (merged; working files under `lanes/{asset}/`) | Every candidate decision (`take`/`skip`/`watch`), reason codes, probability band, score, playbook, model opinion/receipt, profile/policy, condition risk, rank/clear winner/conflict, context card |
| Decision labels | `data/decisions/{mode}/{run_id}/labels.jsonl` | Forward 60s outcome labels per decision |
| Canonical live ticks | `data/ticks/{asset}/{UTC-day}.csv` | Live tick corpus collected by the daemon (replay fallback) |
| Package manifest | `data/models/{asset}/{version}.json` | Asset, version, scope, artifact path, feature schema, candidate policy, observation grid |
| Package metadata | package directory `metadata.json` + `.joblib` files | Feature names/medians, calibration, threshold, model hashes, training provenance |
| Account order journal | `data/trade/{account}-orders.jsonl` | Broker/paper order intents, confirmations, settlements |
| Account day ledger | `data/trade/{account}-ledger/` | Persistent UTC-day PnL/records |
| Unresolved order registry | `data/trade/unresolved-orders.json` | Confirmed orders without settlement evidence (never infer their outcome) |
| Audit/reconciliation artifacts | `data/analysis/audit_20261218/`, `data/analysis/label_repair/` | Historical label repair and data-audit remediation reports; backups under `data/backups/` |
| Sandbox fixtures | `tests/fixtures/v5_fixture_dataset.jsonl`, `v5_fixture_models/`, `v5_fixture_manifests/` | Synthetic wiring fixtures only |

### Counter and execution-event semantics

- `report.summary.trades_total` counts every opened trade, including trades
  that remain unresolved. `resolved` + `unresolved` split those opens;
  `wins`/`losses`/`draws` count resolved outcomes only; an unresolved trade
  contributes zero to `net` until a settlement row exists.
- Run `counters.settlements` is a completion counter: current code separates
  resolved completions (`settlements`) from unresolved completions
  (`unresolved`), but historical snapshots may count an unresolved completion
  in `settlements` (e.g. counter `24` = 23 settled + 1 unresolved). Always
  compute PnL/outcome stats from `trades.jsonl`, `report.json`, and the broker
  journal rather than the raw counter.
- A decision journal `action=take` means the signal was selected, not
  guaranteed to fill. Inspect `events.jsonl`: unexecuted signals carry
  `order_skipped` (e.g. `halted:settlement_timeout`) or `order_rejected`
  (e.g. `CapExceeded`) events, and only `trade_open`/confirmed entries are
  actual positions.

For v5, the decision journal location is controlled by `storage.decision_root`
and the run mode (`paper`, `demo`, `live`). Replay redirects its run root,
ledger root and decision root under `--data-root`.

---

## 4. Using `tools eval_trade`

`eval_trade` reconstructs one trade or candidate from **asset + time**. It is
read-only/offline: it reads runs, candidate ledger, decision journal, tick
store and package artifacts; it never opens the bridge or contacts the broker.

```powershell
# reconstruct the trade near a local time (asset schedule timezone)
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-17 17:02:25"

# time only (latest matching date)
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "17:02"

# reconstruct a candidate even if it was not traded
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-17 17:02:25" --candidate

# narrow to one run/mode/trade
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "17:02" --run <run_id> --mode live

# structured output / saved Markdown + JSON under data/research/trades
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "17:02" --json
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "17:02" --write
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "17:02" --md

# optional historical analog comparison (only existing eval artifacts)
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "17:02" --compare
```

### Reading the card

1. **Header / Engine**
   - `Resolved`: trade vs candidate, run mode, run id.
   - `Engine`: `mode` (`manual` or `trained`), `decision_source`
     (`manual_rubric` / `trained_model`), `signal_set`.
2. **Verdict**
   - Side, stake, payout, open/expiry times, entry/exit prices, expiry move,
     outcome and profit, outcome source (broker vs hypothetical tick label).
   - Manual mode shows **Manual probability**, probability band and score.
   - Trained mode shows **directional probability** (model 1), **filter
     probability** (critic) and package **threshold**, plus expected value.
3. **Tick walk (180s before trigger)**
   - Narrative of pre-trigger price movement and samples; helps explain
     trend/range context and whether the trade was countertrend.
4. **Context card**
   - Trigger-time causal snapshot: location vs value, auction state, structure
     and breakout, volatility state, path block, 180s walk, session phase, and
     the `model_opinion` recorded for that candidate (manual score/evidence or
     trained probabilities/receipt). Missing sections are listed when partial.
5. **Risk engine decision**
   - Stake mode, base stake, actual stake, multiplier, level, reason,
     probability used/source/band, conviction, cap applied. Condition-cautious
     entries show `condition_cautious_fixed` (fixed only, no ladder/dynamic
     amplification). Missing means no risk record was captured for this
     candidate/trade.
6. **Decision journal**
   - The matched `decisions.jsonl` row: `decision_id`, `action`
     (`take`/`skip`/`watch`), `primary_reason`, `reason_codes`, `workflow`,
     `execution_policy`, `engine_mode`, `decision_source`, score,
     `manual_probability`, `probability_band`, `candidate_rank`,
     `clear_winner`, `signal_conflict`, profile id, condition key/action,
     playbook id/status/decision, and journal label when available.
   - For v5 trained rows, `manual_probability` in this journal field is the
     calibrated model probability used for band classification; the model
     receipt is the trained model's own record.
7. **Model receipt (generic)** — trained modes only
   - `model_id`, `version`, `model_generation` (`v5`), `artifact_schema_version`,
     `target` (`win_60s`), `probability`, `rank_score`,
     `feature_schema_version`, feature-name hash, calibration method/points,
     threshold, and attribution (`directional_probability`,
     `filter_raw_score`, `filter_probability`).
8. **Signal and model receipt**
   - Event id/name, reading, trigger, direction/setup, signal time/price,
     levels, admission reason, chain state, package identity, and feature
     attribution from the loaded logistic models (direction and filter) when
     available.
   - In manual mode the attribution section explains that manual decisions
     come from the context card, pinned profile calibration, playbook
     scorecard and condition-risk envelope rather than a trained package.
9. **Execution audit**
   - For a recorded trade: broker request/option id, balance, broker
     created/expiry, fill vs signal slippage, settlement latency/source,
     checks (including broker duration and journal match), anomalies.
   - Candidate-only: states that no order exists and shows the hypothetical
     expiry.
10. **Price reconstruction**
    - Tick count during contract, MFE/MAE, ticks above/below/at entry, key
      ticks around entry/expiry, post-expiry follow-through.
11. **Market context**
    - 1/3/5/10/15-minute pre-trigger moves, session hour/bucket, schedule
      open/entry-buffer status, one-minute bars.
12. **Candidates and funnel**
    - Same-trigger competing candidates, their probabilities, admission and
      hypothetical outcomes; nearby rejection reason counts; opposite-side
      counterfactual from ticks.
13. **Historical analogs**
    - Only if `--compare` and eval artifacts exist; labels in-sample, holdout,
      and live separately. Never treat an analog bucket as promotion evidence.
14. **Evidence**
    - Exact file paths used for the reconstruction: run directory, trades,
      signals, ticks, candidate ledger/labels, decision journal/labels, and
      package metadata.

---

## 5. Question-to-answer map

| Question | Where to look in `eval_trade` / files |
|---|---|
| Why did the engine enter this trade? | Decision journal `action=take`, `primary_reason=signal_selected`, `reason_codes`; v5 model receipt probability vs threshold; manual decision journal profile/playbook/band; Risk engine decision |
| Why was a candidate skipped/rejected? | Candidate ledger `admitted=false`, `reason`; decision journal `action=skip` and `reason_codes` (`below_threshold`, `below_breakeven`, `probability_unknown`, `condition_wait`, `condition_cautious`, `context_veto:*`, `playbook_*`, `cooldown`, `open_trade`, `reentry_chain_*`, `signal_conflict`, `no_clear_signal`) |
| Why this direction (CALL/PUT)? | Candidate `direction`; direction is rule-derived from reading, event direction, price and `poc_3`. The v5 directional model scores that side; it does not pick the side. See `signal.direction`,`reading`, `event_id`, `trigger_level`. |
| Which model/version/threshold was used? | `run.json` package block, Signal & model receipt package line, Model receipt (`version`, `model_generation`, `feature_schema_version`, `threshold`), package `metadata.json` path under Evidence |
| What features drove the model? | Model attribution sections (directional/filter logistic contributions), candidate `v5_features`/`model_features`, and the v5 feature registry documentation |
| Why was the manual decision made? | Decision journal `engine_mode=manual`, profile id, playbook fields, condition fields; Context card `model_opinion.manual`; manual probability and band in Verdict |
| Why did the stake/martingale level change? | Risk engine decision (`stake_mode`, level, reason, band cap, conviction), account martingale/dynamic config, condition policy (`condition_cautious_fixed`); account coordinator/ledger records |
| Did the order actually fill? | Execution audit: fill vs signal slippage, broker created/expiry, option id, checks; `data/trade/{account}-orders.jsonl` and trades journal |
| Was execution anomalous? | Execution audit `checks`, `anomalies`, `clean`; run report reconciliation |
| What happened during/after the contract? | Price reconstruction (MFE/MAE, key ticks, post-expiry); 180s tick walk; market context bars |
| What did competing candidates look like? | Candidates and funnel: same-trigger candidates, admission/reason, hypothetical outcomes, opposite-side counterfactual; decision journal `candidate_rank`, `clear_winner`, `signal_conflict` |
| Was the trade blocked by condition risk? | Decision journal `condition` (key/action/policy/state), Risk engine decision, `last_rejection` in run/status; condition `wait` records hypothetical shadows |
| Is the result statistically meaningful? | No single card is evidence. Use `tools manual journal`, `compare`, eval artifacts, and the validation gate; synthetic, holdout, and live evidence are distinct |

---

## 6. Manual vs trained card differences

| Area | Manual mode | V5 trained mode |
|---|---|---|
| Package needed | No | Yes: schema 8 manifest/artifact pinned in `signal_sets.<name>.packages.<symbol>` |
| Probability source | Pinned profile calibration table (`probabilities_by_total` + family offsets) through playbook scorecard | Directional model -> filter/critic model calibrated probability |
| Admission gate | Profile/global canonical 8-band table + playbook matcher + condition risk + context gate + cooldown/open/reentry + competition | Package threshold/EV + condition risk + context gate + playbook matcher + canonical bands + cooldown/open/reentry + competition |
| Decision journal `engine_mode` | `manual` | `trained` |
| Decision journal `decision_source` | `manual_rubric` | `trained_model` |
| Model receipt | None | Populated on candidate ledger, decision journal, signal context and trade context |
| Feature attribution | Explains manual inputs/context card; no logistic package attribution | Directional and filter logistic attribution when package artifacts load |
| Fixture / current state | Active on committed accounts with pinned aggressive profiles | Wired and sandbox-verified with synthetic fixture; per-asset v5 packages not trained/promoted yet |

---

## 7. Recommended trade review workflow

1. Run `eval_trade` for the trade time in the asset schedule timezone (or pass
   `--utc`/`--tz`). Use `--run`/`--trade-id` if multiple runs share the time.
2. Check **Engine** and **Decision journal** first: was this manual or trained,
   what action/reason, what probability/band, was it a clear winner or
   conflict.
3. For trained/v5: read **Model receipt** and **Signal & model receipt**
   (threshold, calibration, attribution); verify package path/version in
   Evidence. For manual: read profile/playbook/condition in the decision
   journal and `model_opinion.manual` in the context card.
4. Read **Context card** and **Tick walk** for the market state at trigger.
5. Check **Risk engine decision** for stake mode/level/condition cautious
   handling.
6. Check **Execution audit** for fill/settlement integrity and anomalies.
7. Read **Price reconstruction** and **Candidates and funnel** to see what
   happened after entry and what competing candidates existed.
8. For multiple trades or research questions, use `--write` artifacts and the
   raw evidence paths listed at the bottom of the card.

---

## 8. Guardrails and honesty

- No demonstrated edge exists on real data; a single trade is one sample and a
  model probability is a distribution, not certainty.
- Candidate-only outcomes are hypothetical tick labels, not broker settlements.
- Synthetic, holdout, and live evaluation statistics are labeled separately;
  do not mix them.
- The fixture v5 packages under `tests/fixtures/v5_fixture_*` are synthetic
  non-evidence wiring fixtures and must never be promoted.
- The v5 directional model scores the rule-chosen candidate side; it does not
  replace the candidate direction rule in this version.
- Settings, profiles, package artifacts and playbook bundle are static for a
  run; a new package/profile is a new run, never a mid-run switch.
- Manual and trained decisions both write the same decision journal schema;
  missing optional sections in a card mean the record was not present on disk
  for that source/mode/run.

---

## Related Documentation

- [V5 Model Build Playbook](24_V5_MODEL_BUILD_PLAYBOOK.md)
- [Manual Mode and Decision Journal](23_MANUAL_MODE_AND_DECISION_JOURNAL.md)
- [Manual Labels and Decision Journal](../data/12_MANUAL_LABELS_AND_DECISION_JOURNAL.md)
- [Signal Engines](21_SIGNAL_ENGINES.md)
- [ML Pipeline](08_ML_PIPELINE.md)
- [Model Inputs](../data/09_MODEL_INPUTS.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [eval_trade README](../../tools/eval_trade/README.md)
