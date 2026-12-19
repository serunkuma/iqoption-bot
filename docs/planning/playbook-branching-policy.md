# Playbook Branching and Versioning Policy

Status: Current

> Operating rule for the playbook + scorecard work after the v4 all-17 build:
> keep **three branches** - `main` for v4 trading, `v3-research` for v3
> research/testing, and `v5-playbook` for v5 improvements. All branches share
> one `data/` folder and one Signal Engine v6 code path.

---

## 1. Three-branch rule

| Branch | Playbook + scorecard | Role | Runtime status | Mutable? |
|---|---|---|---|---|
| `main` | **v4 price-only** (`config/playbooks/v4/`, v4.0) | Trading branch; demo-watch forward data collection; shared-engine integration | `engine: price_v4` on local demo sandbox with `allow_watch_families: true`; production/live fail-closed | Frozen bundle; no in-place edits |
| `v3-research` | **v3 event/context** (`config/playbooks/v3/`, v3.0; future `v3.1`, `v3.2`, ...) | Research and testing ground for richer event/context/calibration ideas | Research/evaluation only; no trading runtime | Frozen baseline; improvements become new v3.x bundles |
| `v5-playbook` | **v5 playbook + scorecard** (future) | Improvement branch; must beat v4 before promotion | Candidate evaluation only; no trading runtime until gates pass | Separate frozen v5 bundle(s); no runtime cutover |

Rules:

- **`main` is the only branch where trading happens** (currently demo watch
  only; live/production remain fail-closed). It is also the integration branch
  for shared Signal Engine v6 changes.
- **`v3-research` is the experimentation branch.** New modelling ideas are
  tried there as frozen `v3.1`, `v3.2`, ... bundles; they do not touch `main`
  until proven and promoted into a future candidate.
- **`v5-playbook` is the improvement branch.** It develops the next playbook +
  scorecard and must beat v4 on matched untouched evidence before any promotion
  to `main`.
- Shared engine changes land on `main` first, then merge into `v3-research`
  and `v5-playbook`; use `git merge main` (or rebase) to pick them up. Never
  duplicate the signal engine per branch.
- All branches share the same physical `data/` folder (ignored by git). See
  section 2.

See [V6 Signal Engine Architecture](v6-signal-engine-architecture.md) for the
shared-engine contract and clean-ground plan.

### v3.x iteration convention

- **v3.0** is the frozen baseline at `config/playbooks/v3/` (bundle id
  `iq-event-playbook-v3`, schema 3.0.0). Do not overwrite it.
- Improvements are frozen as separate versioned bundles:
  - `v3.1` -> `config/playbooks/v3.1/`
  - `v3.2` -> `config/playbooks/v3.2/`
  - and so on.
- Every v3.x bundle must carry:
  - its own frozen `playbook.json`, `scorecard.json`, `bands.json`,
    `examples/worked_example.json`, and hash `manifest.json`;
  - parent version (`v3.0` or previous v3.x), change summary, feature/label
    schema versions, split definitions, data tail, and validation result;
  - a matched comparison against the previous version on the same holdout
    definitions.
- A v3.x improvement that fails validation stays a documented failed research
  experiment. Only a validated, repeatable improvement should be considered for
  the next tradeable candidate (v5).
- Every v3.x entry is recorded in the iteration log below.

### v4 change rule

- Keep `config/playbooks/v4/` and the demo runtime stable while collecting
  forward demo evidence.
- Do not add unvalidated experimental hypotheses to the demo-trading branch.
- Fixes to the runtime/guard/safety layer are allowed if they do not broaden
  admission; any model/scorecard change must be a new frozen version.
- The demo watchdog remains explicit: `allow_watch_families: true` is
  demo-account-only; live accounts reject it and require `holdout_positive`
  evidence.

---

## 1.1 Shared data folder and shared Signal Engine v6

- **Shared data:** `data/` is gitignored and lives once at the repo's primary
  checkout path. Switching branches in the same checkout keeps it automatically.
  For parallel worktrees, junction/symlink each worktree's `data` to the primary
  `data` folder; commands and ownership rules are in
  [V6 Signal Engine Architecture](v6-signal-engine-architecture.md#2-shared-data-folder).
- **Shared engine:** Signal Engine v6 is one code path with pluggable playbook
  adapters (`v4` on `main`, `v3` on `v3-research`, `v5` on `v5-playbook`).
  Shared engine code lives on `main` and propagates to the other branches; no
  branch gets its own forked engine copy.
- **Trading-state safety:** only `main` may run demo/live order placement.
  `v3-research` and `v5-playbook` must not touch `data/trade/` runtime
  state/accounts/daemons or place orders; they use offline/replay/paper/isolated
  temp data roots while reading shared datasets.
- **Branch-specific outputs:** use version-prefixed report/artifact names per
  branch to avoid overwriting shared `data/analysis/` files.

---

## 2. Versioning and naming collision

There are two different "v5" tracks in this repository:

1. **V5 trained model packages** — existing `v5_features.py`, dataset schema 8,
   package schema 8, and docs `24_V5_MODEL_BUILD_PLAYBOOK.md` /
   `25_V5_TRAINED_MODE_OPERATOR_MANUAL.md`. These are for trained
   `event_driven` packages.
2. **V5 Playbook + Scorecard** — the next iteration of the playbook +
   scorecard branch described in
   [`v5-playbook-scorecard-context.md`](v5-playbook-scorecard-context.md).
   This is a separate playbook/scorecard track, not the same artifact as the
   v5 schema-8 trained package.

When writing code, docs, or commit messages, say **"v5 playbook/scorecard"** or
**"v5 trained package (schema 8)"** explicitly. Do not use `v5` alone where the
meaning is ambiguous.

Frozen bundle directories are append-only by version. Never mutate a frozen
bundle in place to "fix" a scorecard or threshold; create the next version
instead.

---

## 3. Expiry scope decision

**Expanded expiries (2-minute, 3-minute, 5-minute) were discussed/tabled, not
implemented.**

Verified current state:

- Event-driven contract: `EVENT_EXPIRY_SECONDS = 60` and
  `EVENT_LABEL_EXPIRIES = (60,)` in
  `engines/signal/event_driven/contract.py`.
- v6/v3 label contract: `EXPIRY_SECONDS = 60.0` in
  `engines/signal/event_driven/v6_labels.py`.
- v4 playbook/scorecard: `BlitzPolicy.expiry_seconds = 60.0` and
  `EXPIRY_SECONDS`; `engines/signal/price_v4.py` emits 60-second signals.
- No 120s/180s/300s expiry setting or strategy path exists in `settings.json`,
  v3/v4 bundle contracts, or runner signal paths.
- `tools trade buy --size` is a manual diagnostic order CLI only; it is not
  part of any playbook/scorecard signal path.

**Rule:** v5 Playbook/Scorecard stays on fixed 60-second Blitz. Do not mix
2/3/5-minute expiries into v5 unless a separate explicit owner decision defines
the protocol, labels, payout handling, simulation, risk, and versioned branch
for that experiment.

---

## 4. Current branch snapshots (2026-12-19)

### v4 price-only demo-watch branch (`main`)

- Bundle: `config/playbooks/v4/` (`iq-price-playbook-v4`, schema 4.0.0).
- Coverage: **17 assets**, **127 families** = 6 base templates per asset
  (102) + 25 supplemental templates for seven assets with no base watch family.
- Status split: **39 watch**, **88 excluded**, **0 production**.
- Validation: `evidence_status = insufficient_validation`,
  `production_ready = false`; all adjusted p-values `1.0` over 9,860 scanned
  rules.
- Live validation is tiny per family (min 2, median 9, max 37 admitted trades
  across the 39 watch-family arms) and several payouts are not live-verified.
- Demo sandbox: all 17 lanes non-collect-only, fixed $3, `max_open_trades: 17`,
  one position per asset; run as two concurrent lane-set runners (`non_otc`
  10 lanes, `otc` 7 lanes) on the same demo daemon.

### v3 event/context research branch (`v3-research`)

- Baseline bundle: `config/playbooks/v3/` (`iq-event-playbook-v3`, schema
  3.0.0), still frozen.
- Real-data validation snapshot: 17,509 events / 35,018 arms; discovery
  10,778 events / 21,556 arms (2026-12-17); validation 6,521 events / 13,041
  arms (2026-12-18); 138 broker-labelled arms / 34,459 tick-proxy / 421 missing.
- Result: validation AUC `0.5195`, selected-per-event EV `-0.0507`, all 10
  families excluded, `evidence_status = validation_failed`,
  `production_ready = false`.
- Role: research grounding and testing ground, not a trading runtime.

---

## 5. v3.x research iteration log

| Version | Status | Bundle path | Focus / hypothesis | Validation result | Decision |
|---|---|---|---|---|---|
| v3.0 | frozen baseline | `config/playbooks/v3/` | Event-level broker/proxy labels, causal v6 features, discovery-only playbook + scorecard | `validation_failed`; AUC 0.5195; selected EV -0.0507 | Kept as research baseline |
| v3.1 | planned | `config/playbooks/v3.1/` (future) | To be defined from v5 context backlog | — | — |
| v3.2 | planned | `config/playbooks/v3.2/` (future) | To be defined after v3.1 findings | — | — |

Add a row when a v3.x experiment is frozen. A v3.x bundle is not a promotion;
it is a record of what was tested and what the untouched validation said.

---

## 6. Relationship to v5 and promotion

- **v5 Playbook + Scorecard** is developed on branch `v5-playbook`; context and
  gates are in [`v5-playbook-scorecard-context.md`](v5-playbook-scorecard-context.md).
- v3.x is developed on branch `v3-research`; v4 trades only from branch `main`.
- v5 must beat v4 on matched out-of-sample evidence before it can become
  demo-tradeable; promotion means moving the proven frozen artifacts/change to
  `main` (or making `v5` the new main playbook) only after all gates pass.
- Live/production still require production-ready evidence and live-verified
  payout. Until then, `main` remains v4 watch-only and production remains
  fail-closed.

---

## Related Documentation

- [V6 Signal Engine Architecture and Branch Ground Rules](v6-signal-engine-architecture.md)
- [V5 Playbook + Scorecard Context](v5-playbook-scorecard-context.md)
- [V4 Price-Only Playbook and Scorecard Spec](../system/27_V4_PRICE_PLAYBOOK_SCORECARD_SPEC.md)
- [V6 V3 Playbook and Scorecard Spec](../system/26_V6_V3_PLAYBOOK_SCORECARD_SPEC.md)
- [V5 Model Build Playbook](../system/24_V5_MODEL_BUILD_PLAYBOOK.md) — trained
  model packages (schema 8), distinct from the v5 playbook/scorecard track
