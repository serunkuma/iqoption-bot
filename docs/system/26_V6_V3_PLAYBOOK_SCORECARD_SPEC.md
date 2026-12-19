# V6 Signal Engine — V3 Playbook and Scorecard Spec

Status: Current

> Phase-2-first foundation for **Signal Engine v6**: an outcome-derived,
> data-derived **v3 Playbook + Scorecard** built from a broker-primary label
> contract, an independent event-level dataset, and a causal v6 feature
> warehouse. It is the future shared source of truth for manual and trained
> modes; later v6 phases are intentionally not implemented yet.

---

## Branch role and 3.x iteration policy

This v3 bundle is the **research/testing branch** baseline (v3.0). It has no
trading runtime and remains frozen and unmodified. Improvements are tried as
frozen research iterations: `v3.1`, `v3.2`, and so on, each in its own bundle
directory with its own hashes and matched validation report. Proven ideas can
feed the future V5 Playbook + Scorecard; unproven ideas stay documented research
results.

See [Playbook Branching and Versioning Policy](../planning/playbook-branching-policy.md)
and [V5 Playbook + Scorecard Context](../planning/v5-playbook-scorecard-context.md) and
[V6 Signal Engine Architecture](../planning/v6-signal-engine-architecture.md).

---

## 1. Scope and honest result

Implemented in this phase:

- Broker-primary label contract with a calibrated tick-proxy resolver and
  proxy-vs-broker fidelity harness (`engines/signal/event_driven/v6_labels.py`).
- Trade timing fields recorded additively on broker orders (`signal_timestamp`,
  `broker_created_ms`, `broker_accepted_at`, `fill_latency_seconds`).
- Causal v6 feature warehouse (`v6_features.py`, schema `v6.0.0`).
- Event-level dataset builder (`v6_event_dataset.py`).
- Discovery-only v3 playbook/scorecard builder, deterministic scorer, EV bands,
  and frozen bundle verification (`playbook_v3.py`).
- Handoff contracts for later manual/trained/admission/risk phases
  (`v6_handoff.py`).
- CLI `python -m tools playbook_v3 {dataset,build,verify,explain}`.

The frozen bundle `config/playbooks/v3/` was run over the current local data and
is **not production-ready**:

| Field | Real-data result |
|---|---|
| Events / arms | 17,509 events / 35,018 arms |
| Discovery | 10,778 events / 21,556 arms (2026-12-17) |
| Validation | 6,521 events / 13,041 arms (2026-12-18) |
| Assets with both days | 7 OTC lanes |
| Assets with only discovery day | `US2000_N`, `XAUUSD_op`, `USOUSD_op`, `USSPX500_N` |
| Labels | 138 broker-settled arms, 34,459 tick-proxy arms, 421 missing |
| Proxy fidelity (137 broker comparisons) | latency proxy mismatch **1.46%**; broker-entry/broker-expiry diagnostic **0.73%**; decision-entry/broker-expiry diagnostic 6.57% |
| Features screened / stable | 183 screened / 105 stable across blocks |
| Scorecard axes | 5 (one per axis; bounded 0–2 points each) |
| Validation AUC | 0.5195 (gate 0.55) |
| Validation EV (base arms) | mean -0.0705, 5% lower -0.0812 |
| Validation EV (selected per event) | mean -0.0507, 5% lower -0.0876, upper -0.0165 |
| Validation band counts | 10,424 `ev_negative`, 2,617 `ev_positive_low` |
| Playbook families | all 10 families `excluded` on validation |
| Setup / veto rules | 0 setup / 4 veto (all `excluded`) |
| `evidence_status` | `validation_failed` |
| `production_ready` | `false`; `promotion.status = rejected` |

**Interpretation:** the v3 builder works end to end and is fail-closed, but the
current two-day live sample shows no out-of-sample edge. The bundle is a
discovery-candidate source of truth, not a validated trading strategy. Current
live/manual/trained runtime trading is unchanged.

---

## 2. Label contract (`v6.0.0`)

`v6_labels.py` defines outcomes and economics:

- **Broker-settled outcome is authoritative** for any arm linked to a recorded
  broker trade (`candidate_id` in `trades.jsonl` `signal_context`). Normalized
  results: `win`, `loss` (including `loose`/`lose`), `draw` (`equal`/`tie`).
- **Calibrated tick proxy** is used only for unexecuted arms:
  - proxy entry = first tick at/after `timestamp + latency_seconds` (`0.3 s`
    default; fallback to candidate entry price if no fresh tick);
  - proxy expiry = first tick at/after `timestamp + 60.0 + latency_seconds`
    within `max_tick_gap_seconds` (default 2.0 s);
  - outcome = directional price move from proxy entry to expiry; exact ties are
    `draw` (never mapped to a direction).
- **Expected value (EV)** per unit stake uses
  `EV = p_win * payout_rate - p_loss`; net return is `+payout_rate` on win,
  `-1` on loss, `0` on draw. Draws are neutral in EV and excluded from
  decisive-win probability.
- Fidelity is reported as a confusion matrix with competing variants
  (`latency_proxy`, `decision_entry_broker_expiry`,
  `broker_entry_broker_expiry`) so the proxy contract is never mistaken for
  broker truth.

Paper/account records keep their existing broker-order journals; v6 does not
mutate them.

---

## 3. Event-level dataset

`build_event_dataset` scans canonical `data/event_ledger/{mode}/<run>/candidates.jsonl`
rows that carry a `context_card`, then groups arms into an **independent event
row** by `(asset, timestamp, event_id)`.

- Mirror/opposite arms (rotation/continuation, CALL/PUT, different trigger
  levels) stay as `arms` inside one `event_group_id`; the event is the unit for
  grouped validation/CIs and one selection outcome per event.
- Duplicate arm keys are deduplicated and counted; rows without causal context
  are excluded only if `--include-without-context-card` is not passed, so
  coverage is explicit.
- Split policy: when at least two session days exist, the latest UTC session
  day is untouched **validation** and earlier days are **discovery**. With one
  day, the builder falls back to a marked within-day chronological 70/30 split.
- Output schema stores `dataset_schema_version: 1`,
  `feature_schema_version: v6.0.0`, `label_contract_version: v6.0.0`,
  event identity, split, arms, causal features, broker/proxy labels and net
  return.
- Reports go to `data/analysis/v6/event_dataset_report.json`: totals,
  exclusion reasons, per-asset/day coverage, payout rates, label fidelity and
  feature coverage. The large event JSONL is local/gitignored under
  `data/event_datasets/_v6/event_level.jsonl`.

---

## 4. Causal v6 feature warehouse (`v6.0.0`)

`extract_v6_features(candidate_row)` converts trigger-time causal fields into a
flat named numeric mapping. It is deterministic and shared by offline dataset
construction and any future live scorer.

Feature blocks:

| Block | Sources |
|---|---|
| `identity` | event/reading/side/trigger arm identity from candidate fields |
| `event_geometry` | event geometry from `model_features` (`event_*`, raw distances/geometry) and relative `level_*_atr` distances |
| `auction_location` | context-card `location` and `auction_state` (availability, position one-hot, evidence/distances) |
| `structure` | context-card `structure` (short-term one-hot, breakout state, POC migration, failed breakout) |
| `volatility_session` | context-card `volatility` and `session` (state, ratios, phase/day flags) |
| `path_180s` | context-card `path` and `tick_walk_180s` (5-tick path features, walk alignment/excursions/persistence) |

Causality and exclusion rules:

- Never reads labels, outcomes, future ticks, trade records, or post-trigger
  fields.
- Legacy v2 playbook outputs (`playbook_*` in old `model_features`) are
  excluded so the outcome-derived v3 scorecard is not anchored to prior
  playbook scores.
- Duplicate `cc_*` / `path_*` / `walk_*` copies already owned by the explicit
  context extractor are not copied again from `model_features`.
- Missing sections/values become absent (`None`) or explicit `*_available = 0`
  flags; the scorecard applies zero points for missing values
  (`missing_value_policy: zero_axis_points`).

---

## 5. Outcome-first discovery and validation

The builder (`playbook_v3.py`) uses discovery arms only for model construction:

1. **Feature screening**: win-vs-loss AUC and effect size
   (`2*AUC - 1`), support/class-count floors, three chronological discovery
   blocks, same-sign stability across blocks, and Benjamini-Hochberg FDR
   q-values. Identity arm fields are not scorecard inputs.
2. **Axis selection**: one stable discovery feature per axis (`context`,
   `trigger`, `structure`, `volatility_session`, `path_180s`) with a minimum
   absolute effect; missing axes are omitted rather than filled with noise.
3. **Monotonic axis scoring**: cut points placed between adjacent distinct
   quantile values, smoothed bin rates, PAVA monotonic probabilities, integer
   points scaled to the axis max (1 or 2). Orientation is discovered, not
   assumed.
4. **Total calibration**: Beta-shrunk PAVA over discovery total score gives
   `total_to_probability` (decisive-win probability, clipped 0.02–0.98).
5. **EV bands**: `bands.json` stores EV thresholds (`ev_negative` deny,
   `ev_positive_low` allow cap 1.0, `ev_positive_mid` cap 1.25,
   `ev_positive_high` cap 1.5). Bands admit on positive EV; no separate
   break-even threshold vocabulary is used in v3 artifacts.
6. **Families and rules**: family status and setup/veto rules are evaluated on
   untouched validation; status is `production` only when validation support
   and EV lower bound are positive, otherwise `watch`/`excluded`.
7. **Validation gates**: requires both splits, minimum validation events,
   minimum selected-per-event validation support, positive selected and base
   EV lower bounds, and validation AUC ≥ 0.55. If any fails the bundle reports
   `validation_failed`/`insufficient_validation` and `production_ready=false`.

`evaluate_playbook` is the deterministic scoring API. In production mode
(`require_production_evidence=True`) any bundle without positive holdout
evidence denies admission.

---

## 6. Frozen bundle layout

`config/playbooks/v3/` is frozen and hash-manifested:

| File | Contents |
|---|---|
| `playbook.json` | schema `3.0.0`, families, setup/veto rules, evidence status |
| `scorecard.json` | axes, cut points, points, calibration, discovery/validation evaluation |
| `bands.json` | EV admission bands |
| `examples/worked_example.json` | one recorded arm traced through the scorecard |
| `manifest.json` | schema/tool pins, SHA-256 of every file, counts, gates, evidence status, promotion status |

`python -m tools playbook_v3 verify` checks every hash and schema field.
`python -m tools playbook_v3 explain` scores one recorded arm; adding
`--require-evidence` demonstrates fail-closed admission on a
`validation_failed` bundle. The builder report is written to
`data/analysis/v6/v3_playbook_scorecard_report.{json,md}`.

---

## 7. Handoff contracts (later phases, not implemented)

`v6_handoff.py` exposes the shared entry point and pins later phases must
satisfy; it does not activate them:

- `score_candidate(bundle, candidate_row, payout_rate, ...)` extracts causal v6
  features and returns bundle identity, features and playbook/EV evaluation.
- `bundle_identity(bundle_dir)` verifies hashes and returns bundle/dataset pins.
- `handoff_contract()` declares status `not_implemented` and required fields for:
  - manual v6 profiles (`manual_v6_profile`);
  - trained v6 packages (schema 9 reserved; existing v4/v5 packages untouched);
  - admission runtime cutover;
  - promotion governance;
  - risk layer (martingale and dynamic sizing remain downstream features of
    validated probability/EV and are not removed).

Future manual and trained heads must consume the same frozen v3 bundle and v6
feature extractor; agreement between them is not independent evidence.

---

## 8. All-data tick replay simulation

The V6 simulation layer (`engines/signal/event_driven/v6_tick_replay.py`
and `v6_simulation.py`) tests the playbook + scorecard outcome-first with a
stub signal engine over **all collected live and synthetic ticks**:

- **Sources**
  - live: `data/ticks/{symbol}/{UTC-day}.csv` (all 17 active assets Dec 17/18;
    Dec 14/15 extras for US2000_N/XAUUSD_op, Dec 14 for USOUSD_op);
  - synthetic: `data/history/assets/{asset}/synthetic-5s-ticks.csv`
    (`synthetic_5s`, Dec 7/8/10–16 per asset);
  - auxiliary discovery-only: `DXY`, `USSPX500_N` (excluded from active
    17-asset validation headline/gates);
  - `derived-ticks.csv` is not counted as independent data (same candles).
- **Stub signal engine**
  - deterministic 60-second UTC minute grid, first fresh tick at/after the
    minute boundary, CALL + PUT arms in one event group, ≥60s spacing;
  - no live `TriggerEngine`, signal runtime, execution, or broker bridge;
  - causal context card and v6 feature extraction from ticks up to trigger
    time only; schedule-gated via settings lane schedules;
  - calibrated tick-proxy labels (`v6_labels.resolve_proxy_label`, 0.3s
    latency, first tick at/after expiry, 2s max gap, draws neutral).
- **Simulation variants**
  - **A — strict provenance transfer**: discovery = all synthetic days
    (active 17 + auxiliary); validation = all live days for the active 17
    (Dec 18 primary gate, Dec 17 and extras reported separately).
  - **B — all-pre-holdout**: discovery = all synthetic + all live before
    Dec 18 (Dec 14/15/17 where present, active + auxiliary); validation =
    untouched live Dec 18 active 17 only.
- **Asset-neutral model building**: asset-balanced discovery weights,
  chronological block stability, cross-asset sign stability, source sign
  consistency for variant B, FDR screening, one shared probability table and
  EV-band schedule; only payout rate varies by asset.
- **Exposure / provenance**: every row and report keeps `provenance`,
  `asset`, `session_day`, `active_catalog`, `auxiliary`; synthetic metrics
  are discovery diagnostics and never satisfy live validation gates.
- **Artifacts**: replay chunks and manifest under
  `data/event_datasets/_v6_stub/`; reports under
  `data/analysis/v6/simulation/`; candidate bundles under
  `config/playbooks/v3_stub_synthetic/` (A) and
  `config/playbooks/v3_stub_allpre/` (B). Frozen `config/playbooks/v3/` is
  never modified.

```powershell
.\.venv\Scripts\python.exe -m tools playbook_v3 replay --workers 8
.\.venv\Scripts\python.exe -m tools playbook_v3 simulate
```

### Current all-data simulation results (2026-12-18 snapshot)

- Replay corpus: **16,289,132 ticks**, **152,181 events**, **304,362 arms**
  (303,740 labelled, 622 missing) across 19 assets (17 active + 2 auxiliary).
  - live: 9,667 events / 19,334 arms;
  - synthetic: 142,514 events / 285,028 arms.
- Synthetic tick audit: **1,901,064 / 1,901,064 bars matched** source 5s candle
  OHLC exactly (report `synthetic_ohlc_verification.json`).
- Frozen `config/playbooks/v3/` benchmark on the stub replay:
  - live Dec 18 active primary: 4,884 complete events / 4,913 total, 1,502
    selected events, AUC 0.5001, base EV -0.0732, selected EV -0.0583
    (5% lower -0.1013, upper -0.0200), macro 15 sufficient assets AUC 0.4965
    with selected EV -0.0692; 5/15 assets positive point EV, 1/15 positive CI;
  - live Dec 17 active: selected EV -0.0458 (CI -0.0792 to -0.0128);
  - synthetic active: selected EV -0.0717 (CI -0.0798 to -0.0645);
  - no provenance/day view showed positive selected EV.
- New stub-derived candidates:
  - **Variant A (synthetic-only discovery)**: 142,514 discovery events /
    285,028 arms, 179 features screened, **0 stable features**, 0 scorecard
    axes; primary live Dec 18 validation 4,913 events / 4,884 complete, 0
    selected events (no axis can clear EV admission); `validation_failed`,
    `production_ready=false`.
  - **Variant B (all pre-Dec18 discovery)**: 147,268 discovery events /
    294,536 arms, 179 features screened, **0 stable features**, 0 axes;
    live Dec 18 validation 4,913 events / 4,884 complete, 0 selected events;
    `validation_failed`, `production_ready=false`.
  - Both bundles have 4 stub-context families, all `excluded`, and 0 rules.
- **Interpretation:** a neutral 60-second minute-grid stub produced no
  repeatable causal feature signal across the 19 assets; strict FDR, block,
  cross-asset and source-stability gates rejected every screened feature.
  This is an honest no-edge result for this stub; it does not test whether a
  more selective causal stub/signal engine can produce a repeatable edge.
  Bundles `config/playbooks/v3_stub_synthetic/` and
  `config/playbooks/v3_stub_allpre/` are frozen only as failed candidate
  records; nothing is promoted or wired into runtime.

---

## 9. Commands

```powershell
# Build the event-level dataset and coverage/label-fidelity report
.\.venv\Scripts\python.exe -m tools playbook_v3 dataset

# Build/freeze the v3 playbook + scorecard bundle and report
.\.venv\Scripts\python.exe -m tools playbook_v3 build

# Verify hashes/schema or explain one recorded arm
.\.venv\Scripts\python.exe -m tools playbook_v3 verify
.\.venv\Scripts\python.exe -m tools playbook_v3 explain --event-index 0 --require-evidence

# Focused tests
.\.venv\Scripts\python.exe -m unittest tests.test_playbook_v3 -v
```

Option highlights: `dataset` accepts `--latency-seconds`, `--max-tick-gap-seconds`,
`--validation-day`, and `--include-without-context-card`; `build` accepts
support/stability/validation thresholds and `--bundle-dir`; `explain` accepts
`--dataset`, `--event-index`, `--arm-index`, `--payout`.

---

## 10. Limitations and next data needs

- Current real sample is only two UTC sessions (2026-12-17/18); seven OTC lanes
  provide both discovery and validation, four non-OTC lanes only discovery.
  Forward, untouched session days are required before any promotion claim.
- Broker labels cover only 138 linked arms; most arms use the calibrated tick
  proxy. Proxy fidelity is measured on the current linked sample and should be
  re-checked as more broker settlements arrive.
- Validation failed on the current sample (AUC 0.5195, negative selected EV).
  Do not weaken gates or re-activate the bundle until forward validation
  passes; the bundle is intentionally frozen with its failure recorded.
- No manual v6 calibration profiles, trained v6 package, runtime cutover,
  governance runtime, or risk-layer changes are implemented here.
