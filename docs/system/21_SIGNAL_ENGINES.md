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

The frozen v1 bundle lives at `config/playbooks/v1/`:

| File | Contents |
|---|---|
| `playbook.json` | Ten code-labelled playbook entries (DNA, match rules, vetoes, evidence, status/confidence) |
| `scorecard.json` | Seven-axis manual scorecard and per-playbook discovery calibration |
| `manifest.json` | Version, frozen timestamp, hashes, gates, splits, provenance |

The scorecard axes are `location` (0-3), `context` (0-3), `trigger` (0-3),
`structure` (0-2), `volatility_session` (0-2), `risk_expectancy` (0-2), and
`path_180s` (0-2), for a 17-point maximum. Axis thresholds, axis models, the
total cutoff, and the Bayesian-shrunk empirical probability are calibrated on
discovery rows only.

Global vetoes include unclear auction state, dead volatility, closed or
pre-close session, missing 180s walk, continuation after a failed breakout, and
rotation against a strong 180s move without rejection evidence. Promotion gates
apply to the playbook + scorecard selected set: discovery pooled >= 150 across
>= 4 assets (>= 15 each), win rate >= 55%, Wilson low > 0.50, positive EV, >= 2
days, <= 40% single-asset share, and per-asset consistency; holdout pooled >= 40,
win rate above the 0.5376 breakeven, positive EV, <= 40% single-asset share, and
per-asset consistency; live validation with n >= 10 and negative EV downgrades a
playbook to `watch`.

v1 is frozen with two `validated` entries (`pb-e1-continuation-initiative-breakout`
and `pb-e4-rotation-liquidity-sweep-reversal`) and eight `watch` entries at low
confidence. All statistics are replay statistics on synthetic discovery/holdout
ticks and limited live ticks; they are not evidence of a live-tick edge.

### Runtime matcher and matcher policy

`engines/signal/event_driven/playbook_matcher.py` evaluates a trigger-time
candidate and its context card against the frozen bundle. The bundle is loaded
through `manifest.json` and hash-verified; any mismatch fails closed. A separate
static `config/playbooks/matcher-policy.json` owns derived discretionary
features (trend vs range, always-in, countertrend risk, tide/wave/ripple
alignment, invalidation clarity), extra vetoes (middle-of-range without
invalidation, news window, optional strong model/manual disagreement), conviction
weights, sizing-axis weights, and probability-band caps. Policy tuning never
edits the frozen playbook or scorecard.

The matcher returns a causal `playbook_decision` with decision status, matched
playbook IDs, setup/trigger/invalidation/risk blocks, scorecard axis details and
evidence, veto IDs, probability source/band, conviction, and bundle/policy hashes.
Every event-driven candidate ledger row and selected signal context carries the
decision (renderable in `eval_trade` and `tools manual`). The lane `playbook`
setting (`playbook.mode`, global) selects `off`, `shadow`, or `enforce`;
`shadow` logs decisions without blocking orders and `enforce` gates on
`eligible` (default allowed status: `validated`; `watch` is shadow-only and
cannot amplify stake). `settings.json` enables shadow mode for v1. Only
`enforce` uses scorecard ranking/conflict gates; shadow/off ranking stays
legacy probability/score and is order-neutral.

### Risk engine and dynamic stake

`engines/risk/engine.py` sits between the signal engine and execution. Fixed,
martingale, and dynamic stake modes are mutually exclusive; `accounts.<name>.stake`
is the base/minimum in every mode. The risk engine receives the signal,
`playbook_decision`, balance, payout, and optional broker cap, and returns a
journaled `RiskDecision` consumed by paper and Blitz execution; runner calls it
before `on_signal`. Fixed/martingale execution is unchanged in arithmetic.

Dynamic stake is opt-in and disabled by default. It scales upward only from the
base stake:

- probability band gives a cap `B(p)` calibrated in the matcher policy
  (`below_breakeven` 1.0 deny, `edge_low` 1.0 allow_fixed, `edge_moderate` 1.5
  allow, `edge_high` 2.0 allow); `edge_low` is fixed-stake only and never
  amplifies;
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
.\.venv\Scripts\python.exe -m tools playbook inventory
.\.venv\Scripts\python.exe -m tools playbook scan --version v1
.\.venv\Scripts\python.exe -m tools playbook profile --version v1
.\.venv\Scripts\python.exe -m tools playbook walk --version v1
.\.venv\Scripts\python.exe -m tools playbook draft --version v1
.\.venv\Scripts\python.exe -m tools playbook calibrate-scorecard --version v1
.\.venv\Scripts\python.exe -m tools playbook validate --version v1
.\.venv\Scripts\python.exe -m tools playbook freeze --version v1
.\.venv\Scripts\python.exe -m tools playbook verify --version v1
.\.venv\Scripts\python.exe -m tools playbook show --version v1
.\.venv\Scripts\python.exe -m tools playbook match --version v1 --input data\playbooks\v1\discovery\US2000_N.parquet --limit 5
.\.venv\Scripts\python.exe -m tools playbook evaluate-matcher --version v1 --write
```

See [`tools/playbook/README.md`](../../tools/playbook/README.md) for the full
workflow and gates.

### Manual mode, signal-only, and shared candidate competition

Manual mode remains a decision layer over shared event candidates, not a
separate engine. It is selected per account by setting `signal_set` to
`manual` pins `config/manual/XAUUSD_op/balanced.json` for gold). The
manual decision is hard-gated by the canonical probability bands from
`config/playbooks/matcher-policy.json`: `below_breakeven` or unknown probability
denies; `edge_low` allows fixed stake only; `edge_moderate`/`edge_high` allow
dynamic caps 1.5/2.0. Manual probability is the fitted manual calibration curve
if present, else the matcher's `probability_estimate`; manual accounts therefore
need the playbook matcher enabled (`shadow` or `enforce`).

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

Manual profiles are pinned static configurations in `config/manual/`:
`scoring.json` shared offline base defaults and
`XAUUSD_op/{conservative,balanced,aggressive}.json`, three full all-family
profiles (weights/caps/curve, probability bands, score floors, gate, cooldown,
static `condition_risk`). `balanced.json` is currently pinned; switching tier is
a startup edit of `signal_sets.manual.profiles.XAUUSD_op`, never a mid-run
switch. Manual admission/sizing use the pinned profile's bands and condition
policy.

`filters` and `directional` models remain path-feature contracts
(`FILTER_FEATURE_SCHEMA_VERSION` / `PATH_MODEL_FEATURE_SCHEMA_VERSION`); event
features may include optional hour-control terms without invalidating v4
packages. v5 promotion should refine trained risk profiles from out-of-sample
package decisions; current pinned risk profiles are derived from discovery
candidate outcomes by `tools manual fit-trained-risk`. Every candidate decision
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
