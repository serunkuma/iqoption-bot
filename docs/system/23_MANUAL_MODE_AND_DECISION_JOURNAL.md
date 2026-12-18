# Manual Mode and Decision Journal

Status: Current

> How the operator runs manual mode safely: shadow logging, replay practice,
> signal-only execution, pinned static profiles, shared candidate
> competition, and the append-only decision journal.

---

## Mode model

Three orthogonal controls compose cleanly:

| Control | Values | Meaning |
|---|---|---|
| Account / command | `runner.py <account> ...` | The account selects lanes, signal set, risk, port, and records |
| Account signal set | `manual`, `trained` | Whether the account's signal set uses the manual rubric or a trained package |
| Runtime modifier | none, `--paper`, `--signal-only` | Normal orders; local paper settlement with the account's risk; journal-only with no orders (mutually exclusive) |
| Manual workflow | `shadow`, `replay`, `auto` | How manual decisions are captured or produced |

Manual mode is selected per account by setting `accounts.<name>.signal_set` to
`"manual"` (in `settings.json` or the local untracked `settings.test.json`).
The committed accounts use `trained_v4` / `trained_v4_live`; the manual set is
defined in `config/manual/` and wired for both manual and trained coexistence.

`runner.py <account> --signal-only` is an execution suppression parameter, not
a separate engine or account mode. It runs the account's signal engine,
playbook matcher, candidate competition, and risk engine, journals the signal
and hypothetical `risk_decision`, and sends **no** paper/demo/live order. It
keeps the account kind (`demo`/`live`) and risk; signal-only execution tracks
hypothetical 60s settlements so fixed/martingale/dynamic risk sequences advance
without orders. `--test` selects the local gitignored full-copy
`settings.test.json` sandbox on runner commands.

Probability-band admission (manual mode) is a hard gate from
`config/playbooks/matcher-policy.json`:

| Band | Min probability (global fallback) | Admission | Dynamic cap |
|---|---:|---|---:|
| `below_breakeven` | 0.0 | deny | 1.0 |
| `edge_low_1` | 0.537634 (breakeven at 0.86) | allow_fixed | 1.0 |
| `edge_low_2` | 0.555 | allow_fixed | 1.0 |
| `edge_low_3` | 0.57 | allow_fixed | 1.0 |
| `edge_moderate_1` | 0.585 | allow | 1.25 |
| `edge_moderate_2` | 0.60 | allow | 1.5 |
| `edge_high_1` | 0.62 | allow | 1.75 |
| `edge_high_2` | 0.65 | allow | 2.0 |

Manual probability comes from the pinned profile's asset-specific `calibration`
block (integer component points -> axis points 0-15 -> profile family offset ->
profile `probabilities_by_total` table). Admission requires clearing the active
profile table's `edge_low_1` or higher; profile thresholds are never below
break-even and `below_breakeven` or unknown probability denies. `edge_low_*`
bands are fixed-stake only; higher bands allow dynamic caps 1.25/1.5/1.75/2.0.
Manual accounts need `playbook.enabled` with `shadow` or `enforce` (`off` or no
probability denies every manual candidate). Trained mode keeps its package
filter threshold as the primary gate and journals the rubric probability
separately when available; the active 8-band table is journaled as
`probability_band` and caps dynamic stake. Existing trained risk profiles are
untouched and use the global 8-band fallback; pre-v2 gold manual profile files
were deleted, feasible v2 profiles are discovered-search outputs only, and no
manual profile is pinned in the committed `settings.json`.

Coexistence contracts:

- **Shadow playbook mode is order-neutral.** It logs `playbook_decision` on
  candidate cards/decisions but does not rank by scorecard total and does not
  apply playbook/veto rejection. Only `enforce` may change selection or block
  orders.
- **Manual/trained engine parity:** manual and trained paths share cooldown
  (`signal_cooldown_seconds` keyed by event/trigger), open-trade occupancy,
  context-card gate, and re-entry-chain gates. Manual mode additionally applies
  the pinned static profile and its condition-risk envelope, the score floors, and the probability-band
  admission gate; trained mode keeps its package scoring.
- **Candidate family compatibility:** existing v4 trained packages keep their
  legacy six-family universe (no event-2 continuation) unless their metadata
  explicitly declares `event2_continuation: true`. Manual profiles, the
  playbook scanner, and newly trained ten-family packages use all ten families.
  Manual default weights now include event-2 continuation.
- **Journal linkage:** runtime decision rows and labels carry the ledger
  `candidate_id`; journal rows carry `probability_band` (not the old 5-point
  bucket). Replay writes through the same `DecisionJournal` schema under
  `data/decisions/replay/{run_id}` per lane and analytics merge replay and auto rows.
- **Validation/backtest realism:** playbook validation and matcher evaluation
  collapse same-timestamp duplicates, skip opposite-direction conflicts, and
  apply the 60-second per-asset cooldown before computing placed-trade stats.

---

## Workflows

### Shadow (signal logging)

- Candidates and cards are evaluated by the configured manual/trained engine.
- The decision journal records `take` / `skip` / `watch`, primary reason codes,
  scores, playbook/model opinions, and optional operator notes.
- No orders are placed. Use `runner.py <account> --signal-only` to log signals
  without execution.

### Replay

- Loads a historical candidate ledger + labels (and tick store for `eval_trade`).
- `tools manual replay` prints each candidate and context card with the 60s
  label hidden.
- The operator enters `take`, `skip`, or `watch` with optional reason codes and
  manual score/probability.
- The outcome is revealed only after the decision is recorded.
- `--write` writes per-lane replay journals under
  `data/decisions/replay/{run_id}/lanes/{asset}/` and consolidates them to
  `data/decisions/replay/{run_id}/decisions.jsonl`.

### Static per-asset pinned profiles

Manual mode can be automated without mutating files during a run:

- The manual signal set pins exactly one static v2 profile per asset symbol
  (`signal_sets.manual.profiles.<symbol> -> path`) when a feasible profile
  exists; it is resolved once at startup, validated, and hashed. There is
  **no registry, router, auto-route, hysteresis, or mid-run profile switching**.
  No manual profile is currently pinned because the v2 gold search reported all
  tiers infeasible under the no-below-break-even floor.
- New v2 profile files contain only v2 fields: asset-specific `calibration`
  (`probabilities_by_total` + `family_offsets`), canonical `probability_bands`
  and `band_derivation`, `condition_risk`, context gate, cooldown, all ten
  `allowed_families`, and `fit_metadata`. Legacy weights/caps/fitted curves and
  old four-band tables are not accepted for manual probability; `tools manual
  search-profiles` selects on day-blocked discovery OOF only and `tools manual
  validate-profiles` reports holdout/live once without mutation.
- The 180s tick walk contributes three scored evidence terms
  (`walk_alignment`, `walk_persistence`, `walk_footprint`) alongside the
  hour-control `leader`/`spell` terms (copied into event features as optional
  `control_z_1h`/`spell_minutes`). A profile can still veto against-trend or
  missing walks through its context gate.
- The static `condition_risk` envelope maps causal market conditions
  (`volatility.state`, `+auction_state.label`, `+walk_relation`) to
  `allow` / `cautious` / `wait`. Cautious raises floors, forces fixed stake
  (no ladder/dynamic amplification), and extends cooldown; wait blocks entries
  and records hypothetical 60s shadow outcomes. Realized condition
  drawdown/losing-streak breaches move that condition to wait; recovery uses
  the static shadow posterior-confidence rule. Only runtime condition-risk
  state changes; profile/calibration/wiring stay static.
- Offline v2 profile search and validation (`tools manual check-search`,
  `tools manual search-profiles`, `tools manual validate-profiles`) use per-asset
  policies, stability-gated family offsets (`family_offset_mode: stable`), and
  schedule-aware active hours from asset coverage sources. Preflight/search
  audit gates on deployable final calibration table max, realized OOF high-tail
  win rate/support across days, and offset stability; search refuses to run
  when the gate fails. Search fits/selects on discovery-only day-blocked OOF
  under hard tier constraints and writes feasible profiles only; validation is
  read-only and evaluates holdout/live once without mutating profiles. Main
  runtime and offline simulation share pure scoring/band/veto/cooldown/
  cautious-condition helpers. The legacy offline fit/backtest commands and
  `scoring.json` were removed.
- Every decision row records the static profile identity/hash plus
  `condition` (key, action, policy, condition drawdown/streak/shadow state).
- No settings or calibration files are edited mid-run; a new profile requires
  a new run.

---

## Candidate competition and signal conflict

All candidates that pass their gates compete in the same tick/decision window:

1. Rank by playbook/scorecard total when available (only in `enforce`); otherwise by calibrated probability scaled to the 15-point rubric. In `shadow`/`off` playbook modes ranking stays legacy probability/score.
2. A clear winner requires the top candidate to lead by at least the
   `SIGNAL_CONFLICT_MIN_GAP` (currently 2 rubric points) over every other
   admitted candidate.
3. Any other candidate within the gap with the opposite direction is a
   `signal_conflict`.
4. Other within-gap competition is `no_clear_signal`.
5. If no clear winner exists, **stay out**: no signal is emitted, `last_rejection`
   records the gate, and candidate decisions are journaled as `skip` with
   `clear_winner: false`.

There is no separate tournament mode or approval queue. **Signal-only** is an
execution parameter (`--signal-only`); signal conflicts are the merged
competition outcome.

---

## Decision journal

`engines/storage/decisions.py` owns the append-only journal:

```text
data/decisions/{source}/{run_id}/lanes/{asset}/journal.json
data/decisions/{source}/{run_id}/lanes/{asset}/decisions.jsonl
data/decisions/{source}/{run_id}/lanes/{asset}/labels.jsonl
# merged single chronological session files at graceful shutdown:
data/decisions/{source}/{run_id}/journal.json
data/decisions/{source}/{run_id}/decisions.jsonl
data/decisions/{source}/{run_id}/labels.jsonl
```

`source` is the run's mode (`paper`, `demo`, or `live`); replay decisions use
per-lane working files under `data/decisions/replay/{run_id}/lanes/{asset}/`
and the merged single files under `data/decisions/replay/{run_id}/`.
`engines/storage/lane_layout.py` owns this layout; every lane gets its own
`DecisionJournal`/`CandidateLedger`. The merged root files are sorted by time
and match the broker's single chronological journal style. Working lane files
remain under `lanes/` for crash recovery/audit; readers use root files first
and fall back to `lanes/`. Legacy flat rows can be repaired from the tick store
with `python -m tools labels repair --apply`.

Each decision row schema `1.1.0` includes:

- decision/candidate/run identity, timestamp, asset, entry price, event/reading,
  direction, trigger level
- `workflow` (`auto`/`replay`), `execution_policy`, `engine_mode`
- `action` (`take`/`skip`/`watch`), `primary_reason`, `reason_codes`
- scores (playbook axis scores/total/max/min, rank score/source, raw manual
  score/probability)
- `probability_band` (one of the four canonical band ids or `unknown`) and the
  probability used to classify it
- playbook, model opinion, active profile, and policy hashes
- `decision_source`, operator note, process compliance, candidate rank,
  `clear_winner`, `signal_conflict`
- outcome fields filled by `labels.jsonl` at the 60-second expiry

Rejected candidates are labelled too, giving the v5 learning loop a complete
decision set rather than only executed trades.

---

## Reason codes

Canonical codes live in `engines/events/reason_codes.py`:

`accept`, `accept_high_conviction`, `location`, `location_unclear`,
`middle_of_range_no_invalidation`, `context_mismatch`, `auction_state_unclear`,
`reading_inappropriate`, `no_trigger`, `trigger_weak`, `trigger_missing`,
`invalidation_unclear`, `invalidation_missing`, `against_trend`,
`countertrend_risk`, `trend_conflict`, `model_disagreement`,
`model_uncalibrated`, `model_missing`, `volatility_unsuitable`,
`volatility_dead`, `session_closed`, `news_window`, `rule_violation`,
`score_below_cutoff`, `playbook_veto`, `playbook_below_score`,
`playbook_no_match`, `playbook_excluded`, `watch_status`, `signal_conflict`,
`no_clear_signal`, `signal_selected`, `not_selected`, `open_trade`, `cooldown`,
`signal_expired`, `execution_suppressed_signal_only`, `approval_missing`,
`approval_rejected`, `manual_take`, `manual_skip`, `manual_watch`,
`matcher_error`, `below_breakeven`, `probability_unknown`, `unscored`.

---

## Operator commands

```powershell
# inspect / walk / summary
.\.venv\Scripts\python.exe -m tools manual inspect --run latest --candidate 20
.\.venv\Scripts\python.exe -m tools manual walk --run latest --asset US2000_N --reveal
.\.venv\Scripts\python.exe -m tools manual summary --run latest

# decision journal analytics
.\.venv\Scripts\python.exe -m tools manual journal --run latest --format md
.\.venv\Scripts\python.exe -m tools manual journal --run latest --reason-codes

# manual vs model comparison
.\.venv\Scripts\python.exe -m tools manual compare --run latest --model v4 --threshold 0.5376

# interactive replay and fixed/dynamic backtest
.\.venv\Scripts\python.exe -m tools manual replay --run latest --asset US2000_N
.\.venv\Scripts\python.exe -m tools manual backtest --run latest --asset US2000_N --stake-mode fixed
.\.venv\Scripts\python.exe -m tools manual backtest --run latest --asset US2000_N --stake-mode dynamic

# learning dataset export
.\.venv\Scripts\python.exe -m tools manual dataset --run latest --output data\event_datasets\manual\latest.jsonl

# signal-only account lane (keeps account risk; no orders)
.\.venv\Scripts\python.exe runner.py demo --signal-only
.\.venv\Scripts\python.exe runner.py live1 --signal-only

# local experiment sandbox (select manual per account in settings.test.json)
.\.venv\Scripts\python.exe runner.py check demo --test
.\.venv\Scripts\python.exe runner.py demo --test --signal-only
```

`tools eval_trade` now renders the playbook decision, risk decision, manual
decision-journal fields, and a generic `model_receipt` so future v5 packages
need no separate reconstruction path.

---

## Safety rules

- Signal-only never sends orders and does not require broker balance checks;
  its hypothetical settlements update the risk sequence for journaling only.
- Manual admission is gated by the canonical v2 8-band table: below breakeven or
  unknown probability denies; `edge_low_1..3` are fixed stake only; dynamic
  stake amplification is available only at `edge_moderate_1`/`edge_moderate_2`/
  `edge_high_1`/`edge_high_2` (caps 1.25/1.5/1.75/2.0). Do not lower the band
  floors until trades appear. Manual probability is the deterministic v2
  scorecard/table lookup.
- Paper/demo/live execution still goes through guard, payout floor, kill switch,
  balance, exposure, and risk caps. Dynamic stake is validated to require an
  enabled playbook and never exceeds available balance when balance is supplied.
- Watch playbooks and `watch` decisions never auto-amplify stake. In `shadow`
  mode an underlying engine admission is unchanged by the matcher; use
  `enforce` to make watch/veto block orders.
- Settings, matcher policy, scorecard override, profiles, and frozen bundle are
  static for the run.
- Replay never uses future labels or future ticks in features/scores.
- A flat 180s tick walk is neither aligned nor against the trade; it does not
  trigger against-trend vetoes or countertrend penalties.

---

## Related Documentation

- [Manual Labels and Decision Journal](../data/12_MANUAL_LABELS_AND_DECISION_JOURNAL.md)
- [V5 Model Build Playbook](24_V5_MODEL_BUILD_PLAYBOOK.md)
- [Signal Engines](21_SIGNAL_ENGINES.md)
- [Configuration](03_CONFIGURATION.md)
