# Signal Engines

Status: Current

> One lane switch, two exclusive engines. The event engine answers "did a market
> event fire?"; the cycle engine answers "where is this run in its phase?".
> Neither has a demonstrated edge.

---

## The Contract

Both engines live under `engines/signal/` and expose the same trigger surface:

```text
update_from_context(tick, state) -> None
generate_signal(tick=..., state=...) -> Signal | None
```

`engines/signal/runtime.py` owns the `DataEngine`, the `RuntimeState`, the
candidate ledger, and the stale-tick guard. `engines/signal/lane.py` builds the
calibration, the optional package, and the trigger. Exactly one engine is
active per process.

```json
"signal_sets": {
  "my_set": {"engine": "event_driven", "mode": "trained", "packages": {"US2000_N": "data/models/US2000_N/v4.json"}, "risk_profiles": {"US2000_N": "config/risk/US2000_N/risk-v1.json"}}
},
"accounts": {
  "demo": {"kind": "demo", "balance_id": 108121381, "bridge_port": 8767, "signal_set": "my_set", ...}
}
```

Each account selects one signal set; a set is `event_driven` or `cycle_driven`
and has one `mode` (`manual`, `trained`, or `rule`). The engines are
**exclusive**: they switch, they never stack, and they never both open a paper
trade. The committed sets are `trained_v4`, `trained_v4_live`, and `manual`;
`config/cycle_driven.bch.rule.json` is no longer shipped.

---

## Event Engine

`engines/signal/event_driven/`

An auction-event detector plus a weighted decision. It has two modes:

| Mode | Needs an artifact | What decides |
|---|---|---|
| `manual` | no | static weights from the calibration |
| `trained` | yes | a pinned `TrainedPackageEngine` |

The event engine needs real tick profiles for its readiness tier
(`market_ready`), so it cannot be trained on bars alone.

### Candidate context card

Every event-driven candidate carries a deterministic `context_card`
(`engines/signal/event_driven/context_card.py`, schema `1.1.0`) built strictly
from trigger-time data:

- location against the 3-candle value area (`poc_3`, `vah_3`, `val_3`,
  `high_3`, `low_3`, `high_7`, `low_7`), distances in ATR and raw points
- auction-state label (`balance`, `probe`, `acceptance`, `rejection`, `trend`,
  `unclear`) with a documented rule id and evidence
- short-term structure (`HH/HL`, `LH/LL`, `mixed`), breakout/failed-breakout
  state, and one-hour structure
- volatility state (`dead`, `active`, `expanding`, `contracting`, `stable`)
- causal 180-second pre-trigger tick walk (net move, range position, trend
  persistence, final-30s impulse, side-relative MFE/MAE, tick density,
  alignment) computed by `tick_walk.py`
- causal path block (`path`, schema `1.1.0`) with the last five pre-trigger
  ticks and their normalized path-model features from `path_features.py`
- session phase from the lane schedule (`closed`, `pre_close`, `first_hour`,
  `midday`, `close`, `unknown`)
- `model_opinion`: the manual weighted score/evidence or trained package
  probabilities, explicitly marked as input, not the decision
- for v5 packages, `model_opinion.trained.model_receipt` holds the generic
  receipt (`model_id`, `version`, `target`, `probability`, `rank_score`,
  `feature_schema_version`, `calibration`, `threshold`, `attribution`)

The card is persisted on every candidate row in the candidate ledger (schema
v2, `context_card` field) and on the selected signal context. It is built for
both manual and trained event-driven candidates. Missing inputs stay `null`
with a `missing` list; future ticks, labels, and outcomes are never read.

Manual calibration may optionally define `context_card.gate` vetoes (for
example `veto_auction_states: ["unclear"]`, `veto_against_180s_trend`,
`require_180s_walk`) or `context_card.policy` thresholds. A vetoed manual
candidate is recorded as rejected with a `context_veto:<rule>` reason.
`context_card_feature_vector(card)` exposes the causal card sections as numeric
features for future trained packages without changing the current v4 package
schema.

The read-only manual walk tool inspects and summarises cards offline:

```powershell
.\.venv\Scripts\python.exe -m tools manual inspect --run latest --candidate 20
.\.venv\Scripts\python.exe -m tools manual walk --run latest --asset US2000_N --reveal
.\.venv\Scripts\python.exe -m tools manual summary --run latest
```

### Versioned playbooks and manual scorecards

`tools playbook` builds a static, versioned, asset-agnostic event playbook and
an initial manual scorecard from historical tick data. It is a creation and
validation tool; the runtime matcher is separate and may tune the scorecard
without editing a frozen playbook.

The candidate universe is all ten families: five events times two readings
(`rotation` and `continuation`), including event-2 continuation
(`2:continuation`, the edge re-entry bounce). The scanner walks each asset's
synthetic 5s and live tick corpora through `playbook_scan.py`, emitting
flattened causal context-card rows split by UTC date into discovery, holdout,
and live validation.

The active frozen **v2** hard-cut bundle lives at `config/playbooks/v2/`:

| File | Contents |
|---|---|
| `playbook.json` | Ten production code-labelled playbook families (DNA, match rules, vetoes, required evidence); neutral, no shared `score_offset` or evidence |
| `scorecard.json` | Five deterministic integer point axes (`context` 3, `trigger` 1, `structure` 2, `volatility_session` 1, `path_180s` 8; max 15); neutral, no probability table |
| `bands.json` | Canonical 8-band vocabulary/admission/caps and the neutral break-even-anchored global fallback derivation |
| `manifest.json` | Version, production timestamp, hashes for playbook/scorecard/bands, neutral provenance |
| `examples/worked_example.json` | Neutral worked calculation; a pinned profile supplies the asset calibration and family offsets |

The shared bundle is asset-neutral and contains no probability calibration. Each pinned v2 manual profile owns an asset-specific `calibration` block: a discovery-fitted, day-blocked out-of-fold Beta-Binomial/PAVA score table plus stability-gated per-family integer offsets (`-3..+3`; accepted only when the same nonzero offset repeats in >=3 discovery folds, support spans 200 rows / 3 days, and Brier gain >=0.002; otherwise forced 0). `tools/manual/search.py` fits this on discovery only and searches profile controls; the profile's canonical 8-band thresholds are never below break-even. EV and edge are computed after probability; `risk_expectancy` is removed from the scorecard, fixing the v1 circularity. Legacy `config/playbooks/v1/` files remain on disk as historical artifacts only; the runtime rejects non-v2 bundles (no backward compatibility).

Evaluation on existing gold splits (discovery Dec 7-10, holdout Dec 11, live Dec 14-15) is reported honestly: matched production candidates showed holdout 50.24% win / EV -0.0655 and live validation 48.70% win / EV -0.0942 in the original v2 audit. The current profile-local discovery OOF calibration max is ~0.506, below the 0.537634 break-even, so the v2 search reports all three tiers infeasible and no profile is pinned; evidence demonstrates no edge.

### Runtime matcher and matcher policy

`engines/signal/event_driven/playbook_matcher.py` evaluates a trigger-time
candidate and its context card against the frozen v2 bundle. All inputs
(playbook, scorecard, bands, policy) are loaded through `manifest.json` and
hash-verified; any mismatch or v1 schema fails closed. A separate static
`config/playbooks/matcher-policy.json` (schema 2.0.0) owns derived discretionary
features (trend vs range, always-in, countertrend risk, tide/wave/ripple
alignment, invalidation clarity), extra vetoes (middle-of-range without
invalidation, news window, optional strong model/manual disagreement),
conviction weights, sizing-axis weights (no `risk_expectancy`), and the global
8-band fallback. Policy tuning never edits the frozen playbook/scorecard/bands.

The matcher returns a causal `playbook_decision` with decision status, matched
playbook IDs, setup/trigger/invalidation/risk blocks, deterministic scorecard
axis points/components, total/effective score, rubric probability, family
offset, probability source/band, conviction, and bundle/scorecard/bands/policy
hashes. Every event-driven candidate ledger row and selected signal context
carries the decision; every decision journal row records the reproduction
trail. `playbook.mode` is global: `off`, `shadow`, or `enforce`; `shadow` logs
decisions without blocking orders and `enforce` gates on `eligible` (allowed
status default `production`; `watch` is shadow-only and cannot amplify stake).
`settings.json` enables shadow mode for v2. Only `enforce` uses scorecard
ranking/conflict gates; shadow/off ranking stays legacy probability/score and
is order-neutral.

The 8-band vocabulary is canonical everywhere: `below_breakeven` (deny, cap
1.0), `edge_low_1/2/3` (allow_fixed, cap 1.0), `edge_moderate_1` (cap 1.25),
`edge_moderate_2` (cap 1.5), `edge_high_1` (cap 1.75), `edge_high_2` (cap 2.0).
Manual profiles and future trained risk profiles own their threshold tables;
trained regression packages keep their model probability as the primary gate
and journal the v2 rubric probability separately.

### Risk engine and dynamic stake

`engines/risk/engine.py` sits between the signal engine and execution. Fixed,
martingale, and dynamic stake modes are mutually exclusive; `accounts.<name>.stake`
is the base/minimum in every mode. The risk engine receives the signal,
`playbook_decision`, balance, payout, and optional broker cap, and returns a
journaled `RiskDecision` consumed by paper and Blitz execution; runner calls it
before `on_signal`. Fixed/martingale execution is unchanged in arithmetic.

Dynamic stake is opt-in and disabled by default. It scales upward only from the
base stake:

- probability band gives a cap `B(p)` from the active 8-band table
  (`below_breakeven` 1.0 deny; `edge_low_1..3` 1.0 fixed-only;
  `edge_moderate_1` 1.25; `edge_moderate_2` 1.5; `edge_high_1` 1.75;
  `edge_high_2` 2.0); `edge_low_*` never amplifies;
- matcher conviction `C` (`0..1`) combines score margin, weighted axis score,
  probability edge, and multi-timeframe alignment, scaled to zero for non-validated
  or non-passing decisions;
- `stake = base * (1 + (B(p) - 1) * C)`, rounded down to `stake_step` and capped
  by `max_multiplier`, `max_stake`, `max_stake_pct_balance`, balance, and broker
  limits;
- missing/uncalibrated decisions never amplify; dynamic does not chase losses and
  does not persist a martingale streak.

Settings, matcher policy, scorecard, and bundle are snapshotted at run start and
never change mid-run; risk decisions record the policy hash. `tools playbook
evaluate-matcher` reports matcher decisions, veto frequencies, sizing bands, and
a fixed-vs-dynamic stake simulation; an absence of monotonic band performance or
risk-adjusted improvement keeps dynamic disabled.

```powershell
# v2 hard cut: build/freeze and verify the active bundle
.\.venv\Scripts\python.exe -m tools playbook build-v2 --force
.\.venv\Scripts\python.exe -m tools playbook verify --version v2
.\.venv\Scripts\python.exe -m tools playbook show --version v2
.\.venv\Scripts\python.exe -m tools playbook explain --input config\playbooks\v2\examples\worked_example.json
.\.venv\Scripts\python.exe -m tools playbook evaluate-matcher --version v2 --write

# Legacy v1 authoring commands remain available only with explicit --version v1
.\.venv\Scripts\python.exe -m tools playbook inventory
```

See [`tools/playbook/README.md`](../../tools/playbook/README.md) for the full
workflow and gates.

### Manual mode, signal-only, and shared candidate competition

Manual mode remains a decision layer over shared event candidates, not a
separate engine. It is selected per account by setting `signal_set` to
`manual` when a feasible v2 profile is pinned; no manual signal set or gold
profile is currently pinned because the v2 search found no profile at or above
the no-below-break-even floor. Manual probability comes from the pinned
profile's asset-specific `calibration` block (integer component points -> axis
points -> profile family offset -> profile `probabilities_by_total`), and is
hard-gated by the profile's canonical 8-band table: `below_breakeven` or
unknown denies; `edge_low_1..3` are fixed-only; `edge_moderate_1`/
`edge_moderate_2`/`edge_high_1`/`edge_high_2` allow dynamic caps
1.25/1.5/1.75/2.0. Profile `edge_low_1` is never below break-even. Manual
accounts need the v2 playbook matcher enabled (`shadow` or `enforce`); legacy
four-band tables and pre-v2 manual profiles are not supported by the v2 hard
cut.

`runner.py <account> --signal-only` suppresses paper/demo/live order placement
while keeping signal generation, playbook/risk evaluation, journals, and
hypothetical 60s risk settlements for both manual and trained modes. `--paper`
settles locally with the account risk; the two flags are mutually exclusive.

All candidates that pass their gates compete in the same tick: in `enforce`
mode rank by playbook/scorecard total when available, else calibrated
probability scaled to 17; in `shadow`/`off` rank by legacy probability/score.
A clear winner requires at least a 2-point gap over every other admitted
candidate. An opposite-direction candidate inside the gap is `signal_conflict`;
other in-gap competition is `no_clear_signal`; either means stay out with no
signal.

Manual and trained event-driven lanes share `ConditionRiskController`
(`engines/risk/condition.py`). Manual profiles embed `condition_risk`; trained
signal sets pin a per-asset risk profile (`signal_sets.<trained>.risk_profiles.<symbol>`,
default `config/risk/{asset}/risk-v1.json`), validated and loaded once. Both
paths apply the same condition `allow`/`cautious`/`wait` actions, shadow-outcome
tracking, realized condition drawdown/losing-streak breaches, and shadow
posterior-confidence recovery. Trained `cautious` uses probability and
expected-value floors (no manual score curve), forces fixed stake and disables
martingale/dynamic amplification; `RiskEngine` reads the signal's condition
block. Journal rows carry the condition record. Legacy non-package trained
inference fails closed when a pinned risk profile is present. No risk/profile
switching exists mid-run.

Trained tier profiles extend the same risk-profile file with optional `tier`,
`admission` (`min_probability`, `min_expected_value`), and
`signal_cooldown_seconds`. They are a static policy layer over one unchanged
package: admission floors (`max(package threshold, tier floor)` and optional EV
floor), condition-risk envelope, and cooldown are the only tier dimensions;
bands, stake mode, martingale, and position limits remain unchanged. Tier
admission floors below the payout break-even fail closed. Generate all three
tier profiles with `tools signal tier-profiles --package ... --dataset ...
--base-risk ... --write`; `model_receipt`, candidate/decision rows, run
metadata, and `runner.py check` record the selected tier and profile ID.

Manual profiles are pinned static configurations in `config/manual/`:
`{asset}/search-policy.json` is the frozen per-asset v2 search/validation policy;
the legacy `scoring.json` fit config and offline fit commands were removed.
Feasible profiles are written by `tools manual search-profiles` only to
`{asset}/{conservative,balanced,aggressive}.json` with only v2 fields
(`calibration`, canonical fixed `probability_bands`/derivation, condition gate,
cooldown, all ten `allowed_families`, `condition_risk`, `fit_metadata`).
Switching tier is a startup edit of `signal_sets.manual.profiles.<asset>`, never
a mid-run switch. Manual admission/sizing use the pinned profile's calibration,
bands, and condition policy. No manual profile is pinned in the committed
`settings.json`.

`filters` and `directional` models remain path-feature contracts
(`FILTER_FEATURE_SCHEMA_VERSION` / `PATH_MODEL_FEATURE_SCHEMA_VERSION`); event
features may include optional hour-control terms without invalidating v4
packages. v5 packages use artifact schema 8 and the canonical `v5.0.0` feature
registry (`v5_features.py`, 180 causal features); runtime dispatches schema 8
to `TrainedPackageEngineV5` while it keeps `mode: trained`. The v5 filter/critic
model consumes out-of-fold directional probability/margin plus selected v5
features. v5 serving writes `model_receipt` to candidate ledger, decision
journal, signal context, and trade `signal_context`; fixture packages under
`tests/fixtures/v5_fixture_*` are synthetic non-evidence wiring data only.
v5 promotion should refine trained risk profiles from out-of-sample package
decisions; current pinned risk profiles are discovery-derived v1 profiles.
Every candidate decision
is appended to the decision journal (`engines/storage/decisions.py`) with
canonical reason codes, scores, `probability_band` (replacing the old 5-point
bucket), playbook/model opinions, static profile/risk identity, candidate rank,
`clear_winner`, and `signal_conflict`; see
[Manual Mode and Decision Journal](23_MANUAL_MODE_AND_DECISION_JOURNAL.md) and
[V5 Model Build Playbook](24_V5_MODEL_BUILD_PLAYBOOK.md).

---

## Cycle Engine

`engines/signal/cycle_driven/`

A three-to-seven candle streak is the condition; the seven-candle cycle is the
phase; an entry trigger is the event.

| Trigger mode | Needs intra-minute ticks | Entry |
|---|---|---|
| `c8` | yes | first qualifying tick in the forming C8 |
| `bar` | no | the forming candle's open, once per candle |

`bar` mode is the bars-only evaluation path. It replaces the donor's
measured-entry contract with a phase rule:

- early or mid cycle (`position <= 0.5`) follows the streak;
- late cycle fades the streak.

Every bar entry is labelled `trigger_kind = "bar"` so a report can never
confuse it with a measured C8 trigger.

Modes:

| Mode | Needs an artifact | What decides |
|---|---|---|
| `rule` | no | streak, cycle phase, payout floor, probability floor |
| `trained` | yes | a pinned `CycleModel` |

A cycle rule set can still be declared as a signal set with `engine:
cycle_driven`, `mode: rule`, and a `calibration_path`; no committed account
uses one. Lane tick sizes are read from `lanes` and override calibration maps.

---

## The Payout Gate

Both lanes are payout-aware. The cycle engine refuses when
`state.payout_rate < calibration.payout_floor`; the lane validates at startup
that `execution.payout >= payout_floor` so the process does not start into a
configuration where every candidate abstains.

Break-even is `1 / (1 + payout)`. At the account floor of 0.86 that is 53.76%.

---

## Bars-Only Report

`tools/signal` builds non-overlapping bar-close decisions from the broker
candle corpus and applies the same `decide` function the runtime uses.

```powershell
.\.venv\Scripts\python.exe -m tools signal report --asset BCHUSD-OTC --payout 0.86
```

The report prints candidates, selected rows, win rate with a Wilson interval,
EV at the payout, per-day sessions, and the settlement provenance. Settlement
is the `entry + 60s` candle close — a proxy, not a tick observation.

A rule report is a baseline. It is not evidence of an edge, and it does not
pass the [validation gate](09_MODEL_VALIDATION.md) on a point estimate.

---

## Datasets, Training, and Evaluation

The same command group owns both engines' corpora:

| Command | Engine | Input | Output |
|---|---|---|---|
| `signal report` | cycle | broker candles | console / `--json` |
| `signal dataset --engine cycle_driven` | cycle | broker candles | `data/event_datasets/{asset}/cycle_bar.jsonl` |
| `signal dataset --engine event_driven` | event | stored 5s bars (default) | `data/event_datasets/{asset}/event.jsonl` |
| `signal dataset --engine event_driven --ticks ...` | event | live tick corpus | same path |
| `signal train --engine ...` | both | dataset | package + `data/models/{asset}/{version}.json` |
| `signal evaluate` | event | package + dataset | per-fold and pooled metrics |
| `signal inspect` | both | package | the metadata document |

## The Observation Grid

The active US 2000 package `v3` uses grid `tick` and artifact schema 6 with
`candidate_policy: edge_rotation`: candidates are rotation on events 1, 4, 5
only; events 2 and 3 produce no candidates. Schema 5 packages (`v0`-`v2`) still
load with the legacy `full` policy. Live raw ticks are evaluated one per tick.
History has bars, not ticks, so the training corpus is synthetic ticks generated
from the stored 5s bars (`tools history_data synthesize-ticks`,
`provenance=synthetic_5s`): tick count scales with candle range and volume,
timestamps sit inside the bar, and every bar's exact OHLC is preserved. That is
structure, not observation; synthetic rows are never `live`.

The close-5s experiment (`v1`, `close-5s-v1`) is kept only for comparison.

Re-entry chains are a calibration setting (`reentry_chain`), active `chainG`
for US 2000. `engines/signal/event_driven/reentry.py` defines `none` and
`chainA`..`chainG`; the chain accumulates conditions by consecutive settled
losses and can require a different event/trigger, opposite side, top-bucket
probability, or one or more consecutive shadow wins. Both the runtime trigger
and `signal evaluate` use the same `ReentryPolicy`; shadow-confirmation trades
are simulated with the same one-open/cooldown rules and untraded candidates
remain labelled in the ledger with a `sequence` snapshot. Change the chain per signal set (`signal_sets.<name>.reentry_chain`
in `settings.json`) or pass `--reentry-chain chainX` to `signal evaluate`.

`signal evaluate` writes shadow/admission summaries, per-event and per-session
placement breakdowns, skipped-reentry/shadow counts, and candidate records when
`--simulate-execution` is set. The v3 backtest corpus is under
`data/event_datasets/US2000_N/v3_edge_rotation/` (`eval_v3_train.json`,
`eval_v3_holdout.json`, `reentry_chain_grid.json`/`.md`, `backtest_summary.md`);
the baseline `chain none` outputs are kept as `eval_v3_*_none.json`.

Training pins the payout it was fitted at (default 0.86) and writes a manifest
with `promotion_scope` matching the lane (paper or live). The lane resolves
that manifest before the bridge opens and refuses an asset, feature-schema, or
scope mismatch. `signal evaluate --simulate-execution` scores the frozen
artifact with one-open 60s and cooldown placement rules; it is a dataset
measurement, not a live result.

---

## Related Documentation

- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [Donor Absorption Record](../reference/DONOR_ABSORPTION.md)

---

*Last updated: 2026-12-16*
