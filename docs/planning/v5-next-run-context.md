# V5 Next-Run Context

Status: Planning

> One-page handoff for the next model-building session. Detailed methodology is
> in [V5 Model Build Playbook](../system/24_V5_MODEL_BUILD_PLAYBOOK.md).

---

> **Naming note:** this document is the handoff for **V5 trained model packages**
> (schema 8). For the next **V5 Playbook + Scorecard** iteration and branch
> policy, see [`v5-playbook-scorecard-context.md`](v5-playbook-scorecard-context.md)
> and [`playbook-branching-policy.md`](playbook-branching-policy.md).

---

## Current system at a glance

- **Trading repo:** IQ Option Bot; **not** Pocket Auto v3. Do not import donor
  artifacts or restore the removed `engine/` package.
- **Configuration:** single tracked `settings.json` schema 5 with global
  `lanes`, inline `signal_sets`, and `accounts` (`live`, `tournament1`,
  `tournament2`, `tournament3`, `demo`). `settings.test.json` is
  local/gitignored and selected only by runner `--test`.
- **Accounts:** all five use `signal_set: manual` with pinned aggressive profiles
  for the four active lanes and `playbook.mode: shadow`:
  - `live` (REAL ACCOUNT): bridge `8766`, balance `12633665`, fixed $1, max 1.
  - `tournament1` (old live1 / New Year Global Tournament): bridge `8767`,
    balance `1178575504`, fixed $1, max 2.
  - `tournament2` (TOURNAMENT IQ LAUNCH): bridge `8768`, balance `1178610277`,
    dynamic base $5 max multiplier 2.0 / max stake $10, max 4 (all four assets).
  - `tournament3` (TOURNAMENT WEEKEND TREAT): bridge `8769`, balance
    `1178610290`, fixed $1, max 4.
  - `demo` (PRACTICE ACCOUNT): bridge `8777`, balance `108121381`, fixed $1,
    max 4.
- **Lanes:** `US2000_N`, `XAUUSD_op`, `USSPX500_N`, `USOUSD_op`; DXY is excluded
  because no feasible manual profile exists and manual accounts require a
  profile for every lane.
- **Manual set:** per-asset `config/manual/{asset}/search-policy.json` exists
  for all five assets; feasible discovery-search profiles are written to
  `config/manual/{asset}/{conservative,balanced,aggressive}.json`. All five
  committed accounts use `signal_set: manual` with pinned aggressive profiles
  for the four active lanes (`XAUUSD_op`, `US2000_N`, `USSPX500_N`,
  `USOUSD_op`). Preflight: `tools manual check-search --asset <asset>`; search
  writes feasible profiles only and leaves `settings.json` untouched;
  validation is read-only once on holdout/live. Calibration uses day-blocked
  OOF Beta-Binomial/PAVA plus stability-gated family offsets
  (`family_offset_mode: stable`). Active hours are schedule-aware from source
  synthetic ticks for discovery/holdout and the live tick store for live
  validation. Legacy offline fit commands and `scoring.json` were removed. No
  router, auto-route, hysteresis, or mid-run profile switching.
- **Trained risk profiles:** `signal_sets.trained_v4`/`trained_v4_live`
  pin `risk_profiles.<symbol> -> config/risk/{asset}/risk-v1.json` (required
  for every lane). These carry the same `condition_risk` schema as manual
  profiles; trained cautious uses probability/expected-value floors, fixed-only
  stake and no ladder progression. `ConditionRiskController` is shared by both
  modes; journal rows record `condition`.
- **Manual admission:** the canonical 8-band v2 table is a hard gate:
  `below_breakeven`/unknown deny; `edge_low_1/2/3` fixed stake only;
  `edge_moderate_1`/`edge_moderate_2` caps 1.25/1.5; `edge_high_1`/`edge_high_2`
  caps 1.75/2.0. Requires `playbook.enabled` with `shadow` or `enforce`.
- **Playbook bundle:** active hard-cut neutral `config/playbooks/v2/`
  (ten-family playbook, deterministic 15-point scorecard, canonical 8-band
  fallback; no shared probability table/offsets/evidence); `verify --version
  v2` must pass. Asset calibration belongs to profiles. Legacy v1 files are
  historical only and rejected by runtime. Matcher policy is
  separate; tuning it never edits the frozen bundle/scorecard/bands.
- **Decisions/labels:** candidate ledger plus append-only decision journal
  under `data/decisions/{source}/{run_id}/` (per-lane working files under
  `lanes/{asset}/`, merged chronological session files at graceful shutdown;
  probability band, reason codes, scores, 60s labels). Replay writes under
  `data/decisions/replay/{run_id}/` (same per-lane + merged layout).

---

## Do not confuse old and new operations

| Old (historical) | Current |
|---|---|
| `runner.py paper` | `runner.py <account>` with `--paper` or `--signal-only` |
| `--settings settings.live.json` | `settings.json` account name (`live`, `tournament1`-`tournament3`, `demo`); sandbox `--test` |
| `--i-understand-live` | Removed by owner decision; live account command is explicit |
| `settings.live.json`, `settings.demo.json`, `settings.manual.json` | Deleted; schema 5 `accounts` / `signal_sets` |
| `config/event_driven.*.json`, `config/manual_profiles.json`, `config/manual/profiles.json` | Deleted; pinned `config/manual/<asset>/<profile>.json` + inline `signal_sets` |
| `manual_probability_bucket` (5-point) | `probability_band` (canonical v2 8-band vocabulary) |
| Semi-auto approval queue / tournament mode | Signal-only execution + shared candidate competition/`signal_conflict` |

`tests/fixtures/v5_fixture_*` holds synthetic non-evidence wiring fixtures for
the v5 schema-8 path and must never be promoted.

No `--settings` flag, no live confirmation flag, no `paper` subcommand.

---

## v4 legacy boundary

Existing v4 trained packages are legacy for the next phase:

- v4 `full` packages keep the six-family candidate universe unless metadata
  declares `event2_continuation: true`.
- Manual mode, playbook scanner, and new v5 packages cover all ten families.
- Do not train/promote new v4 artifacts or use trained-mode runs as the first
  validation of rebuilt features.
- Build v5 packages first, evaluate against v4 and manual decisions on
  overlapping out-of-sample candidates, then use `--signal-only` → `--paper` →
  demo/live promotion gates.

---

## What is already documented and verified

- `docs/system/24_V5_MODEL_BUILD_PLAYBOOK.md`: feature selection, splits,
  manual-label experiments, training/calibration, manifests, validation gates,
  rollout, packaging.
- `docs/system/23_MANUAL_MODE_AND_DECISION_JOURNAL.md`: workflows, profiles,
  competition, reason codes, commands, safety.
- `docs/data/12_MANUAL_LABELS_AND_DECISION_JOURNAL.md`: journal/label schema,
  causality, learning-loop dataset contract.
- `docs/system/03_CONFIGURATION.md`, `11_RUNTIME_AND_ENTRYPOINT.md`,
  `21_SIGNAL_ENGINES.md`, `RUNBOOK.md`, `README.md`, `AGENTS.md`: schema 5,
  accounts, bands, manual/trained coexistence.
- Closeout verification passed: **579 tests**, `tools/check_docs.py` clean,
  `runner.py check demo/live/tournament2` OK, `tools playbook verify --version v2` OK.

---

## V5 trained-mode wiring status (2026-12-17)

V5 trained mode is wired end-to-end for a fixture package:

- canonical causal feature registry `engines/signal/event_driven/v5_features.py`
  (`v5.0.0`, 180 features across identity, event/auction, path, context card,
  180s tick walk/evidence, and neutral playbook/scorecard structural blocks;
  model/manual opinions excluded);
- v5 dataset schema 8 (`v5_dataset.py`; one candidate row per family) and
  `tools signal dataset --feature-schema v5`;
- v5 two-model package schema 8 (`v5_training.py`, `v5_package.py`):
  directional logistic model plus out-of-fold filter/critic logistic model,
  calibration/threshold selection, paper-scope manifests;
- runtime keeps `mode: trained` and dispatches schema 8 while v4 schema 5/6/7
  and manual mode stay unchanged; v5 features are identical offline/live
  (byte-identical canonical mapping), and `model_receipt` is written to
  candidate ledger, decision journal, signal context, and trade context;
- wiring fixtures live at `tests/fixtures/v5_fixture_*` (synthetic
  non-evidence data); local untracked `settings.test.json` has `trained_v5`
  and a `v5_fixture` account; verified commands:
  - `runner.py check v5_fixture --test --lane-set trading3`
  - `runner.py replay v5_fixture --test --lane US2000_N --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\v5-paper-replay`
  - same replay with `--signal-only` journals decisions without paper trades
- `tests/test_v5_wiring.py` covers feature determinism/causality, dataset →
  train → evaluate, offline/live feature parity, schema dispatch/fail-closed
  scope, and signal-only/paper replay journaling.

No real per-asset v5 package has been trained or promoted yet; the fixture
model must never be promoted. Per-asset feature selection, training,
out-of-sample validation, and paper/demo/live promotion remain the next phase.

## Next-run steps

1. **Confirm local data prerequisites** (gitignored): `data/models` manifests,
   `data/ticks`, `data/history`, optionally `settings.test.json`.
2. **Use manual signal-only for label collection**:
   edit `settings.test.json` or a local copy so `accounts.demo.signal_set =
   "manual"`, then `runner.py check demo --test` and
   `runner.py demo --test --signal-only`; review with `tools manual journal`,
   `compare`, `backtest`, `dataset`.
3. **Finalize v5 feature schema:** causal rebuilt feature blocks, version pin,
   leakage tests, update `docs/data/09_MODEL_INPUTS.md`.
4. **Build v5 datasets:** synthetic/live splits, provenance labels, joined
   manual-decision labels only as auxiliary experiments.
5. **Train/calibrate v5 models:** baseline win-probability + manual imitation /
   ranking / hybrid experiments; record all provenance in manifests.
6. **Evaluate:** find closing stats to compare v4 vs v5 vs manual: placement
   win rate, Wilson CI, EV, calibration, drawdown, per-asset/day consistency,
   conflict frequency; require out-of-sample improvement.
7. **Package paper first:** write `data/models/{asset}/v5.json` with
   `promotion_scope: paper`, run `runner.py check <account>`, signal-only/paper
   review, then demo/live only after explicit gates.

---

## Open guardrails

- No secrets in repo; balance ids committed by owner decision; keep
  `settings.test.json` and `data/` untracked.
- No random time-series splits; no future data in features/labels; ties/draws
  are never mapped to win/loss.
- Dynamic stake remains disabled by default; base stake is the minimum;
  fixed/martingale/dynamic mutually exclusive; settings/profiles/scoring/playbook
  are static for the run.
- No live orders during closeout or signal-only/paper review.
