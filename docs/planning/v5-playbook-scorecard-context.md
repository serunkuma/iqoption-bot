# V5 Playbook + Scorecard Context

Status: Planning

> Context, constraints, baseline numbers, and improvement plan for the next
> playbook + scorecard iteration. This is the **V5 Playbook + Scorecard**,
> distinct from the existing **V5 trained model package** (schema 8). See
> [Playbook Branching and Versioning Policy](playbook-branching-policy.md).

---

## 1. Objective

Build a v5 playbook + scorecard that is **demonstrably better than v4** on
untouched out-of-sample data, before it earns any demo-tradeable role.

v4 proved the operational path: a frozen multi-asset bundle, exact 60-second
Blitz simulation, and a demo-only watch runtime across all 17 assets. It did
not prove an edge:

- v4 is `insufficient_validation`, `production_ready=false`;
- all adjusted p-values are `1.0` over 9,860 scanned rules;
- live support per watch family is tiny (median 9 trades);
- seven assets needed supplemental families selected from a retrospective scan;
- live payout verification is missing for 7 of 17 assets.

v5 should combine the **operational discipline of v4** with the **richer
event/context thinking of v3/v6**, then earn its rank through matched holdout
and forward demo evidence.

### Out of scope for v5.0

- **Expanded expiries (2/3/5 minutes) are tabled and not implemented.** The
  codebase currently fixes event-driven and playbook labels/execution at 60
  seconds (`EVENT_EXPIRY_SECONDS = 60`, `v6_labels.EXPIRY_SECONDS = 60.0`,
  `BlitzPolicy.expiry_seconds = 60.0`). Do not mix horizon expansion into v5.
  If revisited later, it needs a separate decision and contract covering
  protocol, expiries, labels, payout, simulation, risk, and versioning.
- No live/production trading promotion on retrospective numbers.
- No changes to the frozen `config/playbooks/v3/` or `config/playbooks/v4/`
  bundles in place.
- No guessed broker frame names or unverified raw-channel semantics; new data
  channels need captured fixtures and hashes first.

---

## 2. Branch roles and operating model

| Branch / track | Purpose | Current state |
|---|---|---|
| `main` — **v4 price-only** | Demo-tradeable watch branch; collect forward demo outcomes and execution failures | Frozen `config/playbooks/v4/`; demo sandbox wired across all 17 lanes; production/live fail-closed |
| `v3-research` — **v3 event/context** | Research/testing ground; improvements become frozen v3.1, v3.2, ... | Frozen `config/playbooks/v3/` baseline; `validation_failed`; no trading runtime |
| `v5-playbook` — **v5 playbook/scorecard** | Next candidate branch; must beat v4 on matched out-of-sample evidence | Planning only; no runtime wiring yet |

All three branches share the same physical `data/` folder and one shared
Signal Engine v6 code path; see
[V6 Signal Engine Architecture](v6-signal-engine-architecture.md).

Branch rules and the v3.x iteration log live in
[Playbook Branching and Versioning Policy](playbook-branching-policy.md).

---

## 3. Baseline snapshot (2026-12-19)

### 3.1 v4 price-only demo-watch branch

| Field | Value |
|---|---:|
| Assets | 17 |
| Total families | 127 |
| Base templates per asset | 6 (`102` total) |
| Supplemental families (7 assets) | 25 |
| Watch / excluded / production | 39 / 88 / 0 |
| Rules scanned for multiplicity | 9,860 (`580 x 17`) |
| Max adjusted p-value | 1.0 |
| Synthetic ticks behind bundle | 13,933,573 |
| Live ticks behind bundle | 1,751,142 |
| Payout live-verified assets | 10 / 17 |
| Evidence status | `insufficient_validation` |
| Production ready | `false` |

Watch-family arm totals (summed across families; overlapping arms are not
deduplicated portfolio trades):

| Split | Trades | Win rate | EV / trade |
|---|---:|---:|---:|
| Discovery synthetic (`<= Dec 14`) | 2,067 | 63.97% | +0.1864 |
| Validation synthetic (Dec 15-16) | 1,104 | 61.50% | +0.1416 |
| Validation live (Dec 17-19) | 426 | 65.65% | +0.2173 |
| Combined validation | 1,530 | 62.66% | +0.1627 |

Live admitted trades per watch family: **min 2, median 9, max 37**.

v4 demo runtime configuration:

- 17 demo lanes, fixed **$3** stake, `max_open_trades: 17`, one position per
  asset, payout floor **84%**, 60-second Blitz, 5-second bars, 73-bar warmup,
  300-second quiet/cooldown;
- two concurrent runners: `--lane-set non_otc` (10 lanes) and
  `--lane-set otc` (7 lanes) on the same demo daemon;
- `allow_watch_families: true` only for demo; live accounts reject it;
- bundle report: `data/analysis/v6/v4_playbook_scorecard_report.{json,md}`.

### 3.2 v3 event/context research branch

| Field | Value |
|---|---:|
| Events / arms | 17,509 / 35,018 |
| Discovery | 10,778 events / 21,556 arms (Dec 17) |
| Validation | 6,521 events / 13,041 arms (Dec 18) |
| Broker-labelled / proxy / missing arms | 138 / 34,459 / 421 |
| Proxy fidelity (137 linked) | 1.46% latency-proxy mismatch |
| Validation AUC | 0.5195 (gate 0.55) |
| Selected-per-event validation EV | -0.0507 |
| Families | all 10 excluded |
| Evidence status | `validation_failed` |

v3 baseline is the richer event-level feature/validation reference. Its honest
failure is the research grounding for v5, not a reason to delete it.

---

## 4. What v5 must fix

1. **Selection/materiality gap.** v4's headline retrospective positives came
   from small live support and many scanned templates; all adjusted p-values are
   1.0. v5 must pre-register hypotheses/templates and evaluate untouched
   holdout with multiplicity-aware inference.
2. **Feature poverty relative to v3/v6.** v4 uses 29 price-only features on 5s
   bars. v5 should test causal event/context features again (context card,
   180s tick walk/path, structure, auction state, volatility/session) plus
   well-defined price features.
3. **Label and payout fidelity.** v4 uses tick-proxy evaluation for all arms.
   v5 must use broker-primary labels for linked demo orders (where available),
   keep tick proxy only for untraded arms, report fidelity, and require
   live-verified payouts for any asset included in a promotion gate.
4. **Overlapping/duplicate arms.** Multiple families can fire on the same bar
   and the same asset. v5 should define an independent event unit and portfolio
   deduplication so reported trades and EV are not inflated by overlapping
   family arms.
5. **Asset-specific vs pooled calibration.** v4 has 127 per-asset families with
   tiny samples; v3 is fully asset-neutral. v5 should evaluate a hierarchical
   or asset-aware calibration that borrows strength across assets without
   erasing real asset differences.
6. **Raw broker channels.** v4 explicitly deferred spread/bid-ask, volume,
   traders-mood, and secondary `candles-generated` streams. v5 should only add
   channels that are captured and verified with fixtures; payload `volume`
   remains unverified traded volume until proven otherwise.
7. **Forward evidence loop.** v5 should use the v4 all-17 demo watch run as
   forward data: candidate contexts, actual broker settlements, fill latency,
   payout observations, failures, and rejected orders. Demo outcomes are
   forward evidence, not automatically proof of edge.

---

## 5. Proposed v5 improvement pillars

### P1 — Event-level causal context restored

- Reuse v3/v6 causal building blocks: context card, 180s tick walk/path,
  structure, auction/location, volatility/session, schedule.
- Keep v4 price-only features as a baseline block where they add signal.
- Every feature pinned, deterministic, causal, and versioned; no `playbook_*`
  or legacy opinion features copied into the feature vector.
- Feature schema version must not collide with the existing v5 trained-package
  schema (`v5.0.0`); allocate a new playbook feature schema id when implemented.

### P2 — Pre-registered family hypotheses

- Define a small, explicit family library before seeing validation results
  (e.g. overbought fade, oversold bounce, breakout/breakdown continuation,
  failed breakout, EMA/RSI stretch, volatility expansion/compression).
- Thresholds, scorecard axes, and calibration fit on discovery only.
- No selecting family templates because they happened to win on validation.
  Any post-hoc family added after validation must be labelled as such and
  re-tested on a fresh untouched period (or forward demo period).

### P3 — Label, payout, and execution fidelity

- Broker outcome authoritative for linked trades; tick proxy for untraded arms
  with calibrated latency, first tick at/after expiry, max gap, draw neutral.
- Record fill latency and broker accepted/expiry timing; report proxy-vs-broker
  mismatch.
- Resolve payout per asset/day/session from live payout logs where available;
  replace missing payouts before inclusion in promotion gates.
- Keep 60-second Blitz fixed.

### P4 — Asset-aware calibration

- Compare three candidates on discovery: pooled/asset-neutral, asset-specific,
  and hierarchical/shrunk asset calibration.
- Require cross-asset stability (not one asset carrying the result) plus
  within-asset stability across days.
- Avoid 127 tiny-sample tables unless shrunk by a pooled prior.

### P5 — Portfolio/event-level evaluation

- Group arms by `(asset, signal timestamp, event)` and select at most one
  action per event; report both event-level selection and portfolio-level
  results.
- Evaluate after realistic execution constraints: one position per asset,
  account max-open, cooldown/quiet window, schedule gating, payout floor,
  fixed stake, draw handling, overlap.
- Compare v4 and v5 on the **same dates, assets, candidate set, and execution
  rules**.

### P6 — Validation-first protocol

- Discovery fit only; untouched chronological validation days; forward demo
  period after freeze.
- Multiplicity-aware gates (FDR/Bonferroni over the actual pre-registered
  family count; report scanned/retained counts).
- Block-bootstrap EV CIs, support minimums, calibration metrics (Brier/ECE),
  per-day consistency, max drawdown/streak.
- No random time-series splits; no threshold lowering until trades appear.

### P7 — Expanded data capture: bid, ask, and volume

Expanded data collection is part of v5 research. Before v5 feature/model
selection is finalized, the capture layer should collect:

- **Bid / ask / spread:** true best bid and ask per tick where the broker
  provides them, plus derived spread and per-asset capture coverage.
- **Volume:** real broker-reported volume where the asset provides it, with the
  field path/source verified by captured frame fixtures and hashes.

**Asset coverage rules (owner-provided; verify per capture):**

| Asset group | Bid / ask | Volume |
|---|---|---|
| OTC assets (7) | Capture if broker provides; verify field source | **No volume** |
| Non-OTC except `BTCUSD_op` | Capture if broker provides; verify field source | Expected available; verify semantics |
| `BTCUSD_op` | Capture if broker provides; verify field source | **No volume** — the only non-OTC asset without volume |

**Current implementation state (2026-12-19):**

- `TickData` and the tick-store schema have `bid` and `ask` columns, but the
  live ingress currently sets `bid = ask = price`; true bid/ask/spread is not
  yet captured.
- The current `candle-generated` payload's `volume` field is observed as `0`
  and is not stored in the tick store; it is not verified traded volume.
- There is no `volume` column, availability flag, or asset-specific volume
  handling yet.

**Required behavior for expanded capture:**

1. Identify the broker frame(s)/field(s) carrying true bid/ask/volume and pin
   them with captured fixtures and hashes before relying on them.
2. Extend ingress, `TickData`, and `TickStore` to carry true bid, ask, spread,
   and volume with explicit source/availability metadata.
3. Never fabricate or zero-fill missing volume as if it were real. For OTC
   assets and `BTCUSD_op`, store volume as unavailable/null and carry an
   availability flag; feature builders must treat those assets as volume-
   missing, not as zero-volume.
4. Keep backward compatibility/versioning explicit for the tick-store schema;
   old files remain readable and record which columns are populated.
5. Add per-asset capture coverage reporting (bid/ask/volume present vs
   unavailable) and include it in v5 dataset reports.
6. Capture is forward-only: existing ticks are not backfilled.

---

## 6. "Better than v4" acceptance criteria (proposed)

These are the proposed gates for claiming v5 is better than v4. Exact numeric
minimums can be tightened/confirmed by the owner, but the *dimensions* should
not be dropped.

### Research/holdout gates (before demo promotion)

v5 must pass all of:

1. **Frozen pre-registered candidate**: no template selected from validation
   performance after the fact.
2. **Support**: minimum holdout support per included family/asset (existing
   v4 gate: >=100 live validation admitted trades; at least 2 live days) and/or
   an aggregate event-level support gate to be agreed before evaluation.
3. **Positive economics**: admitted EV > 0 on discovery, synthetic validation,
   live validation, and combined validation; block-bootstrap EV lower bound > 0
   (e.g. 90% CI) on validation splits.
4. **Multiplicity-aware evidence**: adjusted p-value < 0.05 after the actual
   pre-registered search; report exact family/rule counts.
5. **Calibration**: Brier/ECE and calibration slope/curve documented; no
   hidden in-sample probability table; missing values fail closed.
6. **Payout reality**: every promoted asset has live-verified payout within the
   evaluation window.
7. **Stability**: positive/acceptable behavior across multiple days and more
   than one asset; no single-trade or single-day dependency.
8. **Safety**: fail-closed production gates unchanged; draw neutral; schedule,
   cooldown, one-position-per-asset, and kill-switch rules preserved.

### Matched comparison against v4

On the same untouched validation and forward demo windows, v5 must beat v4 on
pre-declared metrics, not just one cherry-picked number:

- higher EV per admitted trade and higher decisive win rate (or better
  risk-adjusted return) with acceptable support;
- matched-confidence CI for the EV/win-rate difference should favor v5;
- no worse calibration error, max drawdown, or losing streak beyond agreed
  tolerances;
- better or equal support and clearer event-level deduplication.

If v5 only wins on one retrospective split, one asset, or by reducing support
below the gate, it is not "better than v4"; it stays a research result.

### Forward demo gate (after v5 adapter exists)

- Freeze v5 bundle, add explicit demo-only adapter/family selection with the
  same safety model as v4;
- collect actual demo broker settlements + replay latency/payout evidence;
- compare matched v5 vs v4 demo periods before any promotion recommendation;
- live/production remains fail-closed until all production gates pass.

---

## 7. Milestones and next-session checklist

| Milestone | Deliverable | Acceptance |
|---|---|---|
| M0 | Context + branch policy | This document + branching policy indexed and docs check clean |
| M1 | Data/label audit | Inventory v4 demo outcomes, broker-labelled events, payout coverage, missing channels; pin label contract and feature schema id |
| M2 | v3.1 research experiment | Add/tune one causal feature or labeling improvement in v3 branch; freeze `v3.1` bundle + matched report vs v3.0 |
| M3 | Feature/family pre-registration | Small explicit family set and scorecard axes specified before validation; no post-hoc template selection |
| M4 | Discovery fit + untouched validation | Freeze v5 candidate bundle; report support, EV, CI, calibration, multiplicity, per-asset/day stability |
| M5 | Matched v4 comparison | Same-date/same-event v4 vs v5 comparison report; decision `better/not better` |
| M6 | Demo adapter (only if M5 passes) | Demo-only `v5` runtime path, fail-closed live/production, journaling of broker outcomes |
| M7 | Forward demo evidence | Actual demo settlement comparison vs v4; promotion review |

### Immediate work items for v5 context capture

1. Export a v4 demo-run summary once the all-17 watch runners have collected
   data: fills, settlements, rejections, payout observations, feed gaps, and
   family/asset attribution.
2. Build a candidate-context export schema linking:
   - candidate/decision journal row;
   - v4 family/score/probability/EV;
   - v3/v6 causal feature vector (context card, 180s walk, structure, etc.);
   - broker settlement outcome and timing;
   - tick-proxy label and fidelity diagnostics.
3. Inventory raw broker fields already present in captured frames and identify
   which channels are verified enough for v5 (fixtures + hashes first), starting
   with true bid/ask/spread and volume capture; record per-asset availability
   (OTC assets and `BTCUSD_op` have no volume) and add capture coverage checks.
4. Choose the first v3.1 experiment from the backlog and freeze it separately;
   do not modify `config/playbooks/v3/`.

### Candidate v3.1+ / v5 research backlog

- Restore context-card + 180s tick walk features into the event-level branch.
- Compare asset-neutral vs hierarchical/asset-conditioned calibration.
- Pre-registered family set with event-level deduplication.
- Label fidelity from v4 demo broker settlements vs tick proxy.
- Payout verification coverage across all 17 assets and sessions.
- **Expanded data capture:** true bid/ask/spread and volume where available;
  OTC assets have no volume; `BTCUSD_op` is the only non-OTC asset without
  volume; missing volume must be explicit/unavailable, never zero-filled.
- Verified raw broker channels (spread/bid-ask, volume where available,
  traders-mood, secondary candles-generated stream).
- Calibration/EV band audit under real payouts (including 84% OTC vs 85-86%
  non-OTC/other assets).
- Forward stability/latency analysis from the demo watch branch.
- Any expiry-expansion idea remains outside this backlog until separately
  approved.

---

## 8. Open questions for the owner

1. For v5, should the primary promotion unit be a **portfolio model across all
   17 assets**, **per-asset families**, or both with separate gates?
2. What minimum live/forward support is required for a v5 promotion claim:
   keep v4's 100-per-family gate, use an aggregate event gate, or both?
3. Which raw broker channels/frames carry true bid, ask, and volume in the
   current captures, and what should the capture order be? (Known coverage:
   OTC assets have no volume; `BTCUSD_op` is the only non-OTC asset without
   volume.)
4. How much forward demo data should v4 collect before v5 comparison is judged
   (e.g. fixed number of days/trades per asset)?
5. Is the v3.1/v3.2 branch naming (`config/playbooks/v3.1/`, `v3.2/`) approved?
6. Confirm expanded expiries remain indefinitely tabled unless separately
   proposed.

---

## Related Documentation

- [Playbook Branching and Versioning Policy](playbook-branching-policy.md)
- [V6 Signal Engine Architecture](v6-signal-engine-architecture.md)
- [V4 Price-Only Playbook and Scorecard Spec](../system/27_V4_PRICE_PLAYBOOK_SCORECARD_SPEC.md)
- [V6 V3 Playbook and Scorecard Spec](../system/26_V6_V3_PLAYBOOK_SCORECARD_SPEC.md)
- [V5 Next-Run Context](v5-next-run-context.md) — existing trained-package v5 context
- [V5 Model Build Playbook](../system/24_V5_MODEL_BUILD_PLAYBOOK.md) — trained packages (schema 8)
- [Model Validation](../system/09_MODEL_VALIDATION.md)
