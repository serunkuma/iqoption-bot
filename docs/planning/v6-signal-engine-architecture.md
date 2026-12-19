# V6 Signal Engine Architecture and Branch Ground Rules

Status: Planning

> Clean-ground design for **Signal Engine v6** shared by three playbook
> branches: `main` (v4 trading), `v3-research` (v3 research), and
> `v5-playbook` (v5 improvements). All branches share one local `data/` folder
> and one Signal Engine v6 code path. Full implementation starts after this
> clean-ground setup is accepted.

---

## 1. Branch model

| Branch | Playbook + scorecard | Role | Allowed to place orders? |
|---|---|---|---|
| `main` | **v4 price-only** (`config/playbooks/v4/`) | Trading branch; demo-watch now, production fail-closed; shared-engine integration branch | Yes, only demo watch per existing safety rules; live/production fail-closed |
| `v3-research` | **v3 event/context** (`config/playbooks/v3/` baseline; future `v3.1`, `v3.2`, ...) | Research/testing ground | No; offline/simulation/evaluation only |
| `v5-playbook` | **v5 playbook + scorecard** (future bundle) | Improvement branch; must beat v4 before promotion | No; candidate evaluation only until gates pass |

Rules:

- `main` is the only branch where trading (demo watch) happens.
- `v3-research` and `v5-playbook` never run live/demo order placement against
  the shared account state.
- Shared engine changes land on `main` first, then are propagated to
  `v3-research` and `v5-playbook` by merge/rebase.
- Branch-specific playbook code/bundles stay on their branch; promote only a
  validated frozen artifact/change to `main` (never an in-progress experiment).
- Frozen bundles are immutable (`config/playbooks/v3/`, `v4/`, future
  `v3.1/`, `v3.2/`, `v5/`). Changes create a new version directory.

See [Playbook Branching and Versioning Policy](playbook-branching-policy.md).

---

## 2. Shared data folder

All three branches share the same physical `data/` directory:

```text
C:\Users\sirer\Desktop\iqoption-bot\data
```

`data/` is ignored by git (`/data/` in `.gitignore`), so:

- Switching branches in the main checkout automatically keeps the same `data/`
  folder.
- When using parallel git worktrees, each worktree must expose the shared data
  folder. On Windows, use a directory junction, not a copy:

```powershell
git worktree add ..\iqoption-bot-v3-research v3-research
New-Item -ItemType Junction -Path ..\iqoption-bot-v3-research\data -Target C:\Users\sirer\Desktop\iqoption-bot\data

git worktree add ..\iqoption-bot-v5-playbook v5-playbook
New-Item -ItemType Junction -Path ..\iqoption-bot-v5-playbook\data -Target C:\Users\sirer\Desktop\iqoption-bot\data
```

macOS/Linux equivalent: `ln -s /path/to/iqoption-bot/data <worktree>/data`.

Shared data rules:

- **Shared assets:** ticks (`data/ticks`), history (`data/history`), payouts
  (`data/payouts`), datasets/analysis outputs, canonical decisions/labels.
- **Trading state is main-only:** `data/trade/` (orders, ledgers, daemon
  state, active runners, martingale state, locks) belongs to `main` demo-watch
  trading. Research/v5 branches must not run competing account/daemon/order
  flows against it.
- **Research outputs:** prefix branch-specific reports/artifacts by playbook
  version (`v3...`, `v5...`) so branches do not overwrite each other's reports.
- **Replay/experiments:** prefer isolated temp `--data-root` for destructive or
  experimental replay output; read shared data in place.
- **Never backfill or rewrite shared ticks** without a documented repair and
  backup; capture is forward-only.
- `settings.test.json` is local/ignored and not in git; copy or recreate it
  per worktree only if the branch needs the sandbox. Do not commit it.

---

## 3. Current runtime and signal-engine state

Existing pieces:

- Shared V6 foundations already in the tree under
  `engines/signal/event_driven/`:
  - `v6_labels.py` - broker-primary / calibrated tick-proxy contract
  - `v6_features.py` - causal v6 feature warehouse (`v6.0.0`)
  - `v6_event_dataset.py` - event-level dataset builder
  - `v6_handoff.py` - `bundle_identity`, `score_candidate`, handoff contracts
  - `v6_tick_replay.py`, `v6_simulation.py` - all-data replay/stub tooling
- v3 research implementation:
  - `playbook_v3.py`, `tools/playbook_v3/`, `config/playbooks/v3/`
- v4 trading implementation:
  - `playbook_v4.py`, `tools/playbook_v4/`, `config/playbooks/v4/`
  - `engines/signal/price_v4.py` (`PriceV4Trigger`)
  - `engines/signal/lane.py` supports `event_driven`, `cycle_driven`,
    `price_v4`.
- `engines/signal/runtime.py` is trigger-agnostic and owns the tick loop,
  Data Engine, state, and journals.
- `engines/execution/` owns paper/Blitz settlement and portfolio guard.

Current gap: **playbook scoring is split across trigger-specific paths**
(`TriggerEngine` event_driven vs `PriceV4Trigger` price_v4), and the v3 handoff
contracts are not yet a shared runtime engine. Signal Engine v6 should unify
this without duplicating per branch.

---

## 4. Target shared Signal Engine v6 shape

One shared engine code path with a versioned playbook adapter:

```text
ticks -> Data Engine / tick context -> V6 Signal Engine
                                           |
                                           +-- PlaybookAdapter (v4 on main)
                                           +-- PlaybookAdapter (v3 research)
                                           +-- PlaybookAdapter (v5 on v5 branch)
                                           |
                                           v
                                  Signal + decision journal
                                           |
                                           v
                                  Execution / Portfolio / Risk guard
```

Proposed package location (new work, not created yet):

```text
engines/signal/v6/
├── __init__.py
├── contracts.py       # PlaybookAdapter, BundleIdentity, CandidateDecision
├── engine.py          # shared runtime trigger/orchestration
└── adapters/
    ├── __init__.py
    ├── playbook_v4.py # wraps existing playbook_v4.py behavior first
    ├── playbook_v3.py # research/evaluation adapter only
    └── playbook_v5.py # future branch-only adapter
```

Keep existing `v6_labels.py`, `v6_features.py`, `v6_handoff.py` in place for
compatibility; do not break imports or move them until a separately tested
refactor.

### Adapter contract responsibilities

A `PlaybookAdapter` must expose at least:

- **Bundle identity/verification**: schema/version, bundle id, hash
  verification, `evidence_status`, `production_ready`, allowed watch families.
- **Lane preparation**: required bar/candle grid, warmup, asset-layer/family
  lookup, instance state (quiet/cooldown timers), schedule gating mode.
- **Candidate evaluation**: features/context -> setup matched, scorecard total,
  calibrated probability, EV, EV band, admission decision, reasons, and
  version/family provenance.
- **Signal context**: `signal_context.v6`/playbook fields for journaling
  (bundle id/version, family id, score, probability, EV, band, feature schema,
  evidence status).
- **Fail-closed behavior**: unknown family/bundle, missing calibration, missing
  data, unsupported mode, or production evidence requirement denies cleanly.

### Shared engine responsibilities

- Own bar/candle aggregation and feature/context availability shared by all
  playbook versions.
- Own schedule gating, signal validity/cooldown wiring, and journal payload
  envelope.
- Dispatch to the selected adapter; no playbook-version `if/else` in core.
- Keep demo/live safety gates outside adapters: `allow_watch_families` remains
  demo-only; live production requires `holdout_positive` evidence; dynamic
  stake stays unsupported unless separately approved.
- Preserve existing runtime contracts (`update_from_context`,
  `generate_signal`, warmup payload, signal context) so `runner.py`,
  execution, risk, and reports do not need branch-specific copies.

---

## 4.1 Implementation status (2026-12-19)

The clean-ground slice and the first implementation are now in the tree:

- `engines/signal/v6/` package created with contracts, v4 adapter, manual head,
  native trained head/package schema 9.0.0, shared engine trigger, and
  dataset/training/evaluation pipeline.
- `engine: signal_v6` is accepted by settings/lane/calibration/runtime with
  modes `manual` and `trained`; `settings.test.json` demo sandbox now uses
  `signal_v6` manual on the v4 bundle for all 17 lanes.
- Manual mode passes exact parity tests against legacy `price_v4`.
- Native trained mode works end-to-end with a paper-scope schema-9 package;
  all 17 local trained packages were generated as `insufficient_validation` /
  `production_ready=false` and remain paper-only.
- `tournament3` is configured for the explicit owner-authorized 7-OTC
  `signal_v6` trained live pilot (`live_pilot_accounts: ["tournament3"]`,
  dynamic base $5 / max $10, max 7 open, account `min_payout: 84`); the
  packages remain `insufficient_validation` / `production_ready=false`. All
  other production accounts remain on legacy `event_driven` manual profiles
  and fail-closed `signal_v6` live gates.

See [Signal Engine v6 Specification](../system/28_SIGNAL_V6_ENGINE_SPEC.md).
The planned v3/v5 adapter implementations, native expansion of production
evidence, and any future promotion remain work after this slice.

---

## 5. First implementation slice: v6 engine + v4 playbook on `main`

Before touching v3/v5 runtimes:

1. **Adapter contract + pure tests** on `main`; no behavior change yet.
2. **Wrap v4 as the first adapter**:
   - load/verify `config/playbooks/v4/`;
   - preserve exact v4 5s bar, 73-bar warmup, family matching, quiet/cooldown,
     schedule, EV-band, and `allow_watch_families` behavior;
   - make the existing `price_v4` path call the shared engine or keep a thin
     compatibility wrapper while parity tests prove identical signals/context.
3. **Parity gate:** replay existing v4 fixtures and compare:
   - same signals/timestamps/sides/families;
   - same admission/deny reasons;
   - same score/probability/EV/band and `v4` signal context;
   - same demo-only/live-reject behavior;
   - warmup payload unchanged.
4. **Only after parity** wire `runner.py`, `lane.py`, settings, and telemetry to
   the shared v6 engine while keeping public config fields and safety rules
   compatible.
5. Then `v5-playbook` and `v3-research` adapters can be developed against the
   same contract without touching `main`'s v4 trading path.

### Clean-ground acceptance for this phase

- [x] Working tree clean; branches `main`, `v3-research`, `v5-playbook` share
      the same clean starting commit.
- [x] Shared `data/` path verified (gitignored; worktree junction documented).
- [x] Branch policy + shared-engine architecture docs indexed and docs check
      clean.
- [x] Baseline tests and bundle verification pass.
- [x] No frozen bundles changed; no runtime behavior changed yet.
- [x] First implementation slice (shared v6 engine contract + v4 adapter
      parity + manual/trained modes + native v6 trained package pipeline)
      implemented and verified; production/live evidence gate remains closed
      by design.

---

## 6. Non-goals for clean-ground / first slice

- No full v6 engine implementation yet.
- No v5 runtime, no v3.1 bundle yet.
- No changes to v4 admission thresholds, bundle contents, or expiry (fixed 60s).
- No expanded bid/ask/volume capture implementation yet (documented in
  [`v5-playbook-scorecard-context.md`](v5-playbook-scorecard-context.md) P7).
- No live trading changes.

---

## Related Documentation

- [Playbook Branching and Versioning Policy](playbook-branching-policy.md)
- [V5 Playbook + Scorecard Context](v5-playbook-scorecard-context.md)
- [V6 V3 Playbook and Scorecard Spec](../system/26_V6_V3_PLAYBOOK_SCORECARD_SPEC.md)
- [V4 Price-Only Playbook and Scorecard Spec](../system/27_V4_PRICE_PLAYBOOK_SCORECARD_SPEC.md)
- [V6 Handoff module](../../engines/signal/event_driven/v6_handoff.py)
- [Runtime and Entry Point](../system/11_RUNTIME_AND_ENTRYPOINT.md)
