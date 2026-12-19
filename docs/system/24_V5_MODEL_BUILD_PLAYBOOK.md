# V5 Model Build Playbook

Status: Current

> Repeatable process for building v5 packaged trained signal models from the
> rebuilt feature layer, manual decision labels, and existing v4/path/context
> evidence. V5 trained-mode wiring is implemented (artifact schema 8,
> dataset schema 8, canonical v5 feature registry, two-model package,
> schema-dispatched runtime, and model receipts); per-asset v5 packages are
> not trained yet and the checked-in fixture package is synthetic non-evidence
> wiring data only.

---

## Naming note

This document covers **V5 trained model packages** (schema 8, `v5_features.py`,
`v5_dataset.py`, `v5_training.py`). The separate **V5 Playbook + Scorecard**
iteration is documented in
[`docs/planning/v5-playbook-scorecard-context.md`](../planning/v5-playbook-scorecard-context.md)
and [Playbook Branching and Versioning Policy](../planning/playbook-branching-policy.md).
Do not conflate the two v5 tracks.

---

## Starting state for the next run

Do not start from memory or old chat; use the current schema-5 repository
state below.

### Current runtime and configuration

- `settings.json` (schema 5) is the single tracked document:
  - `lanes[]`: global assets (`US2000_N`, `XAUUSD_op`, `USSPX500_N`,
    `USOUSD_op`) with tick sizes and UTC+03:00 schedules, plus collect-only
    lanes `US30_N` (active_id `1472`), `US100_N` (active_id `1471`), and
    `DXY` (active_id `2325`) that write live ticks to `data/ticks/{asset}`
    without profiles or orders; DXY remains untraded because no feasible manual
    profile exists.
  - `signal_sets`: `manual` (active for every account; pinned aggressive
    profiles for the four lanes), plus retained `trained_v4`,
    `trained_v4_live`.
  - `accounts`: `live` (REAL ACCOUNT, balance `12633665`, port 8766, fixed $1,
    max open 1), `tournament1` (New Year Global Tournament, balance
    `1178575504`, port 8767, fixed $1, max open 2), `tournament2` (TOURNAMENT IQ
    LAUNCH, balance `1178610277`, port 8768, account-level martingale base $3
    ladder $3/$7/$15/$33 max level 4, max open 4), `tournament3` (TOURNAMENT WEEKEND TREAT,
    balance `1178610290`, port 8769, fixed $1, max open 4), and `demo`
    (PRACTICE ACCOUNT, balance `108121381`, port 8777, fixed $1, max open 4).
    All use `signal_set: manual` and `playbook.mode: shadow`.
- `settings.test.json` is a local gitignored full-copy sandbox selected by
  runner commands with `--test`; tools always read `settings.json`.
- `config/manual/{asset}/search-policy.json` is the frozen per-asset v2 search
  policy for `XAUUSD_op`, `US2000_N`, `USSPX500_N`, `USOUSD_op`, and `DXY`; the
  legacy `scoring.json` and offline fit commands were removed. Coverage for
  discovery/holdout comes from each asset's source synthetic tick corpus and for
  live validation from the asset tick store; only scheduled-open UTC hours with
  at least one tick count as active hours. Calibration uses stability-gated
  family offsets (`family_offset_mode: stable`: selected across day-blocked
  folds, same nonzero sign/value in >=3 folds, support >=3 discovery days, Brier
  gain >=0.002, otherwise 0) plus preflight/search audit gates for final table
  break-even reachability, realized OOF high-tail behavior, and offset
  stability. Current preflight passes for all five assets; feasible profiles
  written by search live at `{asset}/{conservative,balanced,aggressive}.json`
  with profile-local calibration, canonical break-even 8-band ladder,
  `condition_risk`, and all ten families; all five committed accounts pin the
  four active-lane aggressive profiles. There is no registry, router,
  auto-route, hysteresis, or mid-run profile switching. Preflight:
  `tools manual check-search --asset <asset>`.
- `config/risk/{asset}/risk-v1.json` holds pinned trained risk profiles
  (`condition_risk`); `signal_sets.trained_v4` / `trained_v4_live` require
  `risk_profiles.<symbol>` for every lane. Manual and trained share
  `ConditionRiskController`; v5 promotion should derive trained profiles from
  package out-of-sample decisions (current pinned v1 profiles remain
  discovery-derived).
- `config/playbooks/v2/` is the active hard-cut neutral bundle (10 production
  families, deterministic 15-point scorecard, canonical 8-band schema; no
  shared probability table, score offsets, or asset evidence);
  `config/playbooks/matcher-policy.json` holds the global 8-band fallback,
  derived matcher features, vetoes, and sizing weights. Asset calibration
  (day-blocked OOF Beta-Binomial/PAVA table + family offsets) lives in pinned
  manual profiles. Legacy v1 files remain historical only. Current trained risk
  profiles carry no band table and use the global 8-band fallback.
- Decision journals live at `data/decisions/{source}/{run_id}/` (single merged
  chronological files at shutdown; per-lane working files under `lanes/{asset}/`);
  replay uses `data/decisions/replay/{run_id}/`. They contain the probability band,
  reason codes, profile/policy hashes, and 60s labels for learning-loop work.
- **V5 trained mode is wired**:
  - `engines/signal/event_driven/v5_features.py` is the canonical causal v5
    feature registry (`v5.0.0`, 180 features in six blocks: candidate identity,
    event/auction geometry, 5-tick path, context-card sections, 180s tick walk
    + direction evidence, neutral structural playbook/scorecard features).
  - `engines/signal/event_driven/v5_dataset.py` builds/validates dataset schema
    8 (one row per candidate family) with forward 60s labels; CLI:
    `tools signal dataset --engine event_driven --asset <asset> --feature-schema v5`.
  - `engines/signal/event_driven/v5_training.py` trains schema 8 two-model
    packages: directional logistic model plus an out-of-fold filter/critic
    logistic model with calibration and threshold selection; metadata pins the
    ordered feature subset, medians, artifacts, calibration, threshold,
    provenance, and playbook hashes.
    - **OOF coverage caveat:** chronological expanding-window OOF uses splits
      `0.50` and `0.80`, so only the last 50% of usable rows receive OOF
      predictions; the first 50% is never evaluated. Directional metrics and
      filter training use that last-half OOF subset, so
      `filter_rows ≈ usable_rows / 2` in metadata. Treat these metrics as
      last-half time-OOF evidence, not full-dataset out-of-sample evidence.
  - `engines/signal/event_driven/v5_package.py` loads schema 8 packages;
    runtime dispatch keeps `mode: trained` and leaves v4 schema 5/6/7 and
    `mode: manual` unchanged.
  - `model_receipt` is written to the candidate ledger, decision journal,
    signal context, and paper/blitz trade `signal_context`.
  - Wiring fixture packages/manifests live under `tests/fixtures/v5_fixture_*`
    (synthetic non-evidence data only). The local untracked
    `settings.test.json` has `trained_v5` and a `v5_fixture` demo account:
    `runner.py check v5_fixture --test --lane-set trading3`;

### Commands available now

```powershell
.\.venv\Scripts\python.exe runner.py demo
.\.venv\Scripts\python.exe runner.py tournament2
.\.venv\Scripts\python.exe runner.py live --paper
.\.venv\Scripts\python.exe runner.py demo --signal-only
.\.venv\Scripts\python.exe runner.py check tournament2
.\.venv\Scripts\python.exe runner.py check live --test
.\.venv\Scripts\python.exe runner.py check v5_fixture --test --lane-set trading3
.\.venv\Scripts\python.exe runner.py replay demo --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay
.\.venv\Scripts\python.exe runner.py replay v5_fixture --test --lane US2000_N --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\v5-paper-replay
.\.venv\Scripts\python.exe runner.py replay v5_fixture --test --lane US2000_N --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\v5-signal-replay --signal-only
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N --feature-schema v5
.\.venv\Scripts\python.exe -m tools manual journal --run latest --format md
.\.venv\Scripts\python.exe -m tools manual compare --run latest --model v4
.\.venv\Scripts\python.exe -m tools manual backtest --run latest --asset US2000_N
.\.venv\Scripts\python.exe -m tools playbook verify --version v1
```

There is no `runner.py paper` command, no `--settings` flag, and no live
confirmation flag. Use the account name as the command and `--paper` /
`--signal-only` as mutually exclusive modifiers.

### v4 legacy boundary

The v4 trained route is **legacy for this next phase**. Existing v4 packages
keep their six-family candidate universe unless metadata explicitly opts into
`event2_continuation`; v4 trained mode is not the target for new runs. Do not
train or promote new v4 artifacts, and do not use trained-mode runs as the
first test of a rebuilt feature layer. Build v5 packages first, then test them
in `--signal-only` and `--paper` before demo/live promotion.

Manual mode is already selectable per account with
`accounts.<name>.signal_set = "manual"` (or in `settings.test.json`); manual
admission requires `playbook.enabled` with `shadow` or `enforce`. Use manual
signal-only runs to collect decision labels while preparing v5.

### Local prerequisites (gitignored)

A clean checkout does not contain `data/models/`, `data/ticks/`,
`data/history/`, or `data/decisions/`. Before running account checks or
training:

1. regenerate or restore the required package manifests/artifacts under
   `data/models/`;
2. ensure the tick/history corpora exist under `data/ticks/` and
   `data/history/`;
3. create `settings.test.json` locally only if experimenting with alternate
   signal sets/stakes; never commit it.

---

## Objective

Build and promote a v5 trained event package for directional win probability
and filter selection that:

- uses the rebuilt causal feature layer (feature selection documented and
  pinned)
- leverages manual-mode decision labels as auxiliary supervision and ranking
  experiments
- is compared against v4 and manual decisions on the same out-of-sample
  candidates
- can be paper-tested first and only later promoted to live scope under the
  existing gates

The primary promotion target is calibrated 60-second win probability. Manual
imitation and learning-to-rank are auxiliary experiments, not substitutes for
out-of-sample win-probability calibration.

---

## 1. Feature selection and schema

### Inputs

- Rebuilt v5 feature sources: event/context card, path features, tick-walk
  features, and any newly rebuilt auction/microstructure features.
- Feature selection must be causal by construction: every feature available at
  trigger time and no future/outcome/label fields.
- Manual labels/reason codes are not silently mixed into the win-probability
  feature vector unless explicitly versioned; auxiliary targets live in a
  separate experiment schema.

### Process

1. List candidate feature blocks and their provenance (synthetic/live,
   normalization, missing-value rules).
2. Screen on discovery only: missingness, variance, leakage audit, correlation
   with target, and out-of-fold stability.
3. Keep a minimal explainable feature set; drop unstable or redundant features.
4. Pin `feature_schema_version`, `feature_names` ordering, and derived feature
   schema in the v5 package metadata.
5. Update `docs/data/09_MODEL_INPUTS.md` and the event model tests before
   training.

### Acceptance

- deterministic feature order and pinned schema version
- zero future-field access in feature tests
- missing values handled consistently between offline dataset and live serving

---

## 2. Datasets and splits

- Use stored synthetic ticks derived from 5s bars for historical training where
  needed and live ticks separately for validation; never mix provenance labels.
- Build event datasets via the existing `tools signal dataset` route with v5
  schema.
- Split chronologically by UTC day/session:
  - discovery/training days
  - holdout day(s)
  - later live-tick validation slice
- Never random-split time series.
- Include manual decision-journal labels as a separate joined table for
  auxiliary experiments, preserving decision timestamps and reason codes.

---

## 3. Manual-label experiments

From `tools manual dataset` + `tools manual compare`:

1. **Manual imitation classifier** — predict `take`/`skip` from causal
   context/card features. Measure out-of-sample AUC and agreement, but do not
   treat it as profitability.
2. **Learning-to-rank model** — rank competing candidates using manual
   preference/rank and reason codes; evaluate selection quality and conflict
   reduction.
3. **Hybrid win model** — train v5 win-probability model with feature blocks
   plus explicit auxiliary/manual-derived features where leakage-safe; compare
   against plain win-probability v5 and v4.

For every experiment record the label definition, train/holdout dates, feature
schema, manual journal hash, and whether manual labels were targets or features.

---

## 4. Training and calibration

1. Train baseline logistic models plus any candidate nonlinear model; keep the
   model family and hyperparameters in the manifest.
2. Calibrate probabilities with the existing calibration-curve approach;
   record calibration points/method and payout assumption (default 0.86,
   breakeven 53.76%).
3. Select filter threshold and estimated value rules on discovery, then lock
   them before holdout scoring.
4. Save directional and filter artifacts with deterministic versions and
   attribution metadata.
5. Write package metadata/manifest under `data/models/{asset}/{version}.json`
   with `promotion_scope: paper` first.

Required manifest fields:

- `artifact_schema_version`, `version`, `asset(s)`, `promotion_scope`
- target definition (`win_60s`, auxiliary flags)
- `feature_schema_version`, feature names/ordering
- manual-label schema/version and journal reference if used
- training corpus provenance, date ranges, row counts, code commit
- calibration method/points, threshold, payout floor
- artifact paths and hashes
- model attribution metadata

---

## 5. Evaluation gates

Evaluate on holdout and live-tick validation using the same frozen package:

- placement-aware win rate, Wilson CI, EV, per-asset/day consistency
- calibration error and reliability
- drawdown, losing streaks, exposure under fixed stake
- comparison against v4 and manual catalogue/shadow decisions on overlapping
  candidates
- signal-conflict/no-clear-signal frequency if competition logic is enabled
- no lookahead and unpromoted-scope checks

A package below the 53.76% breakeven on held-out evidence is not an edge.
AUC/accuracy alone is not promotion evidence.

---

## 6. Paper and live rollout

1. Promote paper manifest only after holdout/live validation report is attached.
2. Run `runner.py check <account>` and a signal-only/paper session (`runner.py <account> --signal-only` or `--paper`); inspect decision
   journal/`eval_trade` receipts and match rate.
3. Local paper session (`runner.py <account> --paper`): observe tick-ingress
   warm-up, real-time serving drift, conflicts, and settlement/report
   reconciliation.
4. Demo run: same package with demo gates.
5. Live promotion requires the existing live gate: pinned balance id, live
   scope manifest, pinned account balance, kill switch, and explicit operator
   decision. No package is auto-promoted to live.

---

## 7. Packaging and `eval_trade` compatibility

`eval_trade` already renders:
- playbook and risk decisions
- manual decision-journal fields
- a generic `model_receipt` mapping

V5 serving should populate `model_receipt` with generic keys:
`model_id`, `version`, `target`, `probability`, `rank_score`,
`feature_schema_version`, `calibration`, `threshold`, `attribution`.
This keeps trade autopsy working without v5-specific code paths.

---

## 8. Next-run checklist

- [ ] finalize rebuilt v5 feature schema and docs
- [ ] build discovery/holdout datasets with pinned provenance
- [ ] train baseline + manual-imitation + ranker + hybrid experiments
- [ ] run `tools manual journal/compare/dataset` on available decision journals
- [ ] evaluate v4 vs v5 vs manual on held-out live ticks
- [ ] write paper manifest and run `runner.py check <account>`
- [ ] signal-only/paper review before any demo/live rollout
- [ ] update `AGENTS.md` decisions and model manifest pins

---

## Related Documentation

- [V5 Next-Run Context](../planning/v5-next-run-context.md)
- [Manual Mode and Decision Journal](23_MANUAL_MODE_AND_DECISION_JOURNAL.md)
- [Manual Labels and Decision Journal](../data/12_MANUAL_LABELS_AND_DECISION_JOURNAL.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [Signal Engines](21_SIGNAL_ENGINES.md)
- [ML Pipeline](08_ML_PIPELINE.md)
