# Signal Engine v6 Specification

Status: Current

> Shared Signal Engine v6 (`engine: signal_v6`) with pluggable playbook
> adapters and static `manual` / `trained` decision heads. On `main` it runs
> the frozen v4 price-only playbook + scorecard; live remains fail-closed
> until evidence gates pass, except for the explicit owner-authorized
> `live_pilot_accounts` override. This is engine/runtime readiness and a
> scoped live pilot, not a validated edge.

---

## 1. Scope and current status

Implemented:

- Shared package `engines/signal/v6/`:
  - `contracts.py` - engine/mode/package/schema identifiers
  - `calibration.py` - `SignalV6Calibration`
  - `adapters/playbook_v4.py` - v4 bundle verification/family selection/scoring
  - `heads/manual.py` - v4 deterministic manual head
  - `heads/trained.py` - native v6 trained head
  - `features.py` - causal trained feature contract
  - `package.py` - native v6 trained package schema `9.0.0`
  - `engine.py` - shared 5s-bar trigger/runtime engine
  - `training.py` - v4-candidate dataset builder, training, evaluation, gates
- Runtime integration:
  - `engines/signal/calibration.py`, `lane.py`, `runtime.py`
  - `settings.py` accepts `signal_sets.<name>.engine: signal_v6` with
    `mode: manual|trained`
  - `runner.py` check/lane metadata shows v6 bundle/mode/package/families
    plus `live_pilot`
  - `engines/execution/paper.py` and `blitz.py` preserve `engine`, `mode`,
    `live_pilot`, `v4`, `model_receipt`, `playbook_decision`, and `signal_v6`
    signal context
  - `engine: signal_v6` supports dynamic stake through a self-contained,
    matcher-policy-compatible sizing decision (canonical v2 probability bands
    and conviction components) while fixed and martingale remain available
  - schema 5 accounts accept optional `min_payout` per account (percent)
- Local demo sandbox `settings.test.json`:
  - `demo` account uses `signal_set: signal_v6`, mode `manual`, v4 bundle,
    `allow_watch_families: true`
  - all 17 lanes enabled; existing two-lane-set runner model preserved
  - backup: `data/backups/settings.test.before-v6.json`
- All-17 paper-scope v6 trained packages generated locally under
  `data/models/{asset}/v6_trained.json` with datasets under
  `data/event_datasets/{asset}/v6_trained.jsonl` and summary at
  `data/analysis/v6/signal_v6_trained_packages_summary.json`.
  **All are `insufficient_validation`, `production_ready=false`,
  `promotion_scope=paper`** because the v4 playbook bundle itself is
  `insufficient_validation` and live support/evidence gates are not met.
- OTC packages were regenerated and verified on 2026-12-19 with current ticks:
  DOTUSD_OTC, LTCUSD_OTC, SOLUSD_OTC, ETHUSD_OTC, TRON_OTC, XPTUSD_OTC, and
  COFFEE_OTC all remain paper-scope `insufficient_validation`; live sample sizes
  are tiny (4-34 admitted setups) and COFFEE/SOL live AUC is below 0.55.

Production/live status:

- `settings.json` now configures `tournament3` for an **owner-authorized live
  pilot** on the 7 OTC lanes via `signal_sets.signal_v6_otc`
  (`live_pilot_accounts: ["tournament3"]`), fixed watch opt-in, trained mode,
  base $5 dynamic stake with max $10 / max 7 open trades, and account
  `min_payout: 84`. The other accounts remain on legacy `event_driven` manual
  profiles with the global 86% floor.
- `live_pilot_accounts` is a deliberately narrow, auditable override for the
  listed account names only; it permits watch families and paper-scope /
  insufficient-validation bundle+package while still enforcing bundle hash
  verification, package schema/asset/family checks, EV band admission,
  dynamic-stake caps, kill switch, journal, and ledger. Unlisted live accounts
  remain fail-closed and require a `production_ready` bundle (`holdout_positive`)
  plus a `production_ready` `holdout_positive` live-scope package.
- The live pilot is **not evidence of an edge** and did not change the package
  evidence statuses (`insufficient_validation`, `production_ready=false`).

Default engine identifier: **`signal_v6`**. Version labels are kept distinct:

- playbook bundles: `v3`, `v4`, `v5` (playbook/scorecard)
- engine: `signal_v6`
- native trained package: **v6 trained package**, schema `9.0.0`
- legacy trained packages: v5 schema-8 packages remain on legacy
  `event_driven`; v6 does not wrap/import them.

---

## 2. Engine architecture

```text
ticks -> SignalEngineV6 (5s bars + runtime trigger surface)
            |
            +-> PlaybookV4Adapter (bundle verify, family selection, scorecard/EV)
            |
            +-> ManualHead (manual mode)  -> evaluate_v4_candidate
            |
            +-> TrainedHead (trained mode)
                    -> SignalV6TrainedPackage (schema 9.0.0)
                    -> playbook setup/state/schedule precheck
                    -> model probability + EV bands + evidence gates
            |
            v
    Signal + signal_context.v4 + model_receipt + signal_v6
```

Shared engine responsibilities:

- 5-second internal bars, 73-bar warmup, stale-bar-close guard
- setup freshness/quiet window, cooldown, one entry per bar/family state
- schedule gating, active-trade block, candidate selection (highest
  calibrated probability; bundle order tie-break)
- 60-second fixed Blitz duration and 8-second signal validity
- signal/context/receipt shapes and execution/journal handoff
- fail-closed bundle/package/evidence checks

V4 adapter responsibilities:

- verify bundle hashes/schema (`playbook_v4.verify_bundle`)
- filter families by asset, status, `enabled_families`/`disabled_families`,
  and `allow_watch_families` rules
- manual evaluation delegates to `evaluate_v4_candidate`
- trained precheck validates family/setup/freshness/cooldown/schedule and
  supplies playbook score/probability/EV as model inputs
- EV bands come from the v4 bundle `bands.json`

### Manual mode

- Mode: `manual`
- Decision path: v4 family setup -> scorecard total -> profile-local calibrated
  probability -> EV bands -> admission.
- Exact behavioral parity with legacy `price_v4` verified by
  `tests/test_signal_v6.py::SignalV6ManualTest.test_manual_parity_with_price_v4`.
- Signal context includes `engine=signal_v6`, `mode=manual`,
  `meta head=manual_v4`, the v4 block, and `model_receipt`.
- Legacy `event_driven` manual profiles are not ported into v6.

### Trained mode

- Mode: `trained`
- Package: native **v6 trained package**, schema `9.0.0`, package format
  `signal_v6_trained`, feature schema `signal_v6_trained.1.0.0`.
- Candidate universe: v4 playbook families for the asset.
- Features (fixed ordered list):
  - 29 `PRICE_FEATURE_NAMES` from `playbook_v4` (causal 5s bar features)
  - `playbook_score`, `playbook_max_score`, `playbook_probability`,
    `playbook_expected_value` (causal v4 deterministic evaluation)
  - one-hot `family::<family_id>` for the asset's enabled v4 families
- Model: logistic regression stored as JSON coefficients/means/scales/intercept
  (scikit-learn fit at build time; no pickled artifacts required at inference).
- Runtime admission:
  - family/setup/freshness/cooldown/schedule precheck from v4 adapter
  - package must bind exact playbook bundle id/schema/file hashes
  - package asset and family coverage must match the lane/bundle
  - predict calibrated win probability; enforce `admission.min_probability`
  - compute EV from model probability and payout; apply v4 EV bands
  - demo/watch can run paper/insufficient packages only with
    `allow_watch_families: true`; live requires package and bundle production
    evidence plus live promotion scope
- Signal context carries both playbook and model fields:
  - `signal_context.v4` (playbook evaluation/features)
  - `signal_context.model_receipt` (engine, mode, package id/hash/probability)
  - `signal_context.signal_v6` (engine, mode, head, package/playbook/decision)

---

## 2.1 Dynamic stake (signal_v6)

When `execution.dynamic_stake.enabled` is true and `playbook.enabled` is in
`shadow`/`enforce`, `signal_v6` emits a self-contained `playbook_decision` block
into signal context (journaled by paper/Blitz). It uses the canonical v2
probability bands from `config/playbooks/matcher-policy.json`:

- `probability_used` = admitted model probability (trained) or playbook
  probability (manual)
- `band_cap` = canonical band cap (`edge_low_*` fixed-only cap 1.0;
  `edge_moderate_*`/`edge_high_*` caps 1.25/1.5/1.75/2.0)
- `conviction` = weighted blend (policy `conviction_weights`) of score margin,
  axis strength, normalized probability edge over payout breakeven, and setup
  alignment (1.0 for an admitted setup)
- `RiskEngine` keeps base stake as the hard minimum, scales stake by
  `base * (1 + (band_cap - 1) * conviction)`, and applies `max_multiplier`,
  `max_stake`, balance, broker cap, and `stake_step` rounding.

With base $5, `max_multiplier: 2.0`, `max_stake: 10.0`, stake ranges from $5
(edge-low/fixed-only bands) to $10 (top band with full conviction). The sizing
block is deterministic and causal and is recorded in `signal_context`.

---

## 3. Configuration examples

### Manual v6 on demo sandbox

```json
{
  "engine": "signal_v6",
  "mode": "manual",
  "payout_floor": 0.84,
  "signal_cooldown_seconds": 300.0,
  "playbook_bundle": "config/playbooks/v4",
  "allow_watch_families": true,
  "enabled_families": [],
  "disabled_families": []
}
```

### Trained v6 signal set

```json
{
  "engine": "signal_v6",
  "mode": "trained",
  "payout_floor": 0.84,
  "signal_cooldown_seconds": 300.0,
  "playbook_bundle": "config/playbooks/v4",
  "allow_watch_families": true,
  "enabled_families": [],
  "disabled_families": [],
  "packages": {
    "AXY": "data/models/AXY/v6_trained.json"
  }
}
```

For normal live accounts, `allow_watch_families` must be false/absent and both
the playbook bundle and v6 trained package must carry production evidence. The
explicit owner-authorized exception is `live_pilot_accounts: ["<account>"]`
(only valid with `mode: trained` and `allow_watch_families: true`):

```json
{
  "engine": "signal_v6",
  "mode": "trained",
  "payout_floor": 0.84,
  "signal_cooldown_seconds": 300.0,
  "playbook_bundle": "config/playbooks/v4",
  "allow_watch_families": true,
  "enabled_families": [],
  "disabled_families": [],
  "live_pilot_accounts": ["tournament3"],
  "packages": {
    "DOTUSD_OTC": "data/models/DOTUSD_OTC/v6_trained.json"
  }
}
```

Rules:

- `signal_v6` cannot combine `profiles`, `risk_profiles`, `calibration_path`,
  or `reentry_chain`.
- manual mode cannot combine `packages`; trained mode requires a package
  manifest for every non-collect-only lane in the run.
- `live_pilot_accounts` is restricted to `signal_v6` trained mode with watch
  families enabled; other accounts/live runs remain fail-closed.
- `dynamic_stake` is supported for `signal_v6` with matcher-policy probability
  bands and conviction sizing: `base_stake` is the floor, band caps up to
  `max_multiplier`, and explicit `max_stake`/broker/balance caps apply.
- Fixed and martingale account risk layers and all existing execution/guard/kill
  switch/ledger safety remain unchanged.

---

## 4. Native v6 trained dataset and training

CLI: `python -m tools signal_v6 {dataset,train,evaluate,verify-package}`

Commands:

```powershell
.\.venv\Scripts\python.exe -m tools signal_v6 dataset --asset AXY
.\.venv\Scripts\python.exe -m tools signal_v6 train --asset AXY --dataset data\event_datasets\AXY\v6_trained.jsonl --write
.\.venv\Scripts\python.exe -m tools signal_v6 evaluate --asset AXY --dataset data\event_datasets\AXY\v6_trained.jsonl --package data\models\AXY\v6_trained.json
.\.venv\Scripts\python.exe -m tools signal_v6 verify-package --asset AXY --package data\models\AXY\v6_trained.json
```

Dataset:

- Built from v4 watch/production families on synthetic and live tick series.
- Uses the v4 base rule simulation (schedule, quiet, cooldown, tick resolution,
  60s Blitz, draw-neutral outcome).
- Rows include asset/family/side, timestamps, session day, provenance, split,
  outcome/label, net return, raw price features, playbook evaluation, and the
  fixed feature vector.
- Splits: discovery synthetic (`<= 2026-12-14`), synthetic validation
  (`2026-12-15/16`), live validation (all live days by default).
- Writes JSONL plus `.meta.json` with bundle identity/hashes, feature names,
  family IDs, split counts and dataset SHA-256.

Training/gates:

- Fit only on decisive discovery rows (`win`/`loss`; draws excluded from model
  fit and kept neutral in metrics).
- Standardized logistic regression (`C=0.5`, balanced class weight).
- Evaluates discovery, synthetic validation, and live validation: support,
  wins/losses/draws, win rate, EV, selected support/EV, Brier, AUC, days.
- Gate fields: `bundle_production_ready`, discovery/synth/live selected support,
  live days, live selected EV positive, live AUC >=0.55, provenance separation.
- Package `evidence_status` is `insufficient_validation` while live selected
  support is below 100, live days < 2, or the v4 bundle is not production-ready;
  `production_ready=true` requires every gate.
- `promotion_scope: live` is refused unless all gates pass; the package loader
  also rejects `promotion_scope: live` without `production_ready=true`.
- Current all-17 run: every package is paper-scope and
  `insufficient_validation` because the v4 bundle is itself
  `insufficient_validation` and live support/AUC gates are not all met.

---

## 5. Safety and limitations

- `config/playbooks/v4/` remains `insufficient_validation`,
  `production_ready=false`; the v6 engine does not change that.
- The only `signal_v6` live account is the explicit owner-authorized
  `tournament3` OTC pilot (`live_pilot_accounts`); its packages remain
  `insufficient_validation` and `production_ready=false`. There is no validated
  edge across these assets and no automatic promotion path. All other accounts
  stay on legacy event-driven manual profiles.
- Expanded expiries (2/3/5 minutes) remain tabled and unimplemented; both modes
  use fixed 60-second Blitz.
- Expanded data collection (true bid/ask/spread and volume, availability-aware;
  OTC assets and `BTCUSD_op` have no volume) is v5 research context, not
  implemented in this engine slice.
- v3 and v5 adapters are not implemented yet; v3 remains research/testing and
  v5 remains planning on its branch.
- Legacy schema-8 v5 trained packages are not loaded by `signal_v6`.
- `SignalEngineV6`'s trained package is an asset-level model with family
  one-hot; per-family or hierarchical models remain future v5 work.

---

## 6. Verification

Focused tests:

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_signal_v6 -v
```

Key tests:

- manual parity with legacy `price_v4` (signal fields, warmup, v4 block)
- demo runner places a `signal_v6` manual order and journals v6 context
- live rejects watch-family opt-in; unknown family fails closed
- native v6 trained package train/verify/evaluate round trip and tamper/asset
  mismatch rejection
- trained engine emits `V6_*` signal with model receipt, places demo order,
  and rejects bundle-mismatched packages
- explicit live-pilot override allows the configured account only, still logs
  `live_pilot=True`, and paper-runs dynamic stake with size capped at $10

Demo and tournament3 checks:

```powershell
.\.venv\Scripts\python.exe runner.py check demo --test --lane-set non_otc
.\.venv\Scripts\python.exe runner.py check demo --test --lane-set otc
.\.venv\Scripts\python.exe runner.py check tournament3 --lane-set otc
```

---

## Related Documentation

- [Playbook Branching and Versioning Policy](../planning/playbook-branching-policy.md)
- [V6 Signal Engine Architecture](../planning/v6-signal-engine-architecture.md)
- [V4 Price-Only Playbook and Scorecard Spec](27_V4_PRICE_PLAYBOOK_SCORECARD_SPEC.md)
- [V5 Playbook + Scorecard Context](../planning/v5-playbook-scorecard-context.md)
