# Manual Labels and Decision Journal

Status: Current

> Data contract for manual/auto decision records, their 60-second labels, and
> how they feed the v5 learning loop without lookahead.

---

## Sources

| Artifact | Owner | Purpose |
|---|---|---|
| `data/event_ledger/{mode}/{run_id}/candidates.jsonl` | `CandidateLedger` | Every evaluated candidate, features, context card, 60s labels |
| `data/decisions/{source}/{run_id}/decisions.jsonl` | `DecisionJournal` | Every take/skip/watch decision with reason codes, probability band, and scores (`source` = paper/demo/live) |
| `data/decisions/{source}/{run_id}/labels.jsonl` | `DecisionJournal` | Forward 60s outcome label per decision |
| `data/decisions/replay/{run_id}/decisions.jsonl` | `tools manual replay --write` | Interactive replay decisions through the standard `DecisionJournal` schema, with revealed outcome |
| `data/event_datasets/manual/{run_id}/manual_decisions.jsonl` | `tools manual dataset` | Joined learning dataset (decision + candidate context card + label) |

Both journals are append-only and JSONL. Closing a run writes missing labels
instead of inventing outcomes.

---

## Decision row schema 1.0.0

Required identity and timing fields:

- `decision_id`: `{source}-{run_id}-d{sequence:08d}`
- `schema_version`: `"1.0.0"`
- `source`: `paper` / `demo` / `live` / `replay` (account kind stays in run metadata; signal-only sets `execution_policy=signal_only`)
- `run_id`, `candidate_id` (when joined), `timestamp`, `asset`, `entry_price`
- `event_id`, `reading`, `direction`, `direction_code`, `trigger_level`

Workflow and policy fields:

- `workflow`: `auto` or `replay`
- `execution_policy`: `signal_only` / `paper` / `demo` / `live`
- `engine_mode`: `manual` or `trained`
- `decision_source`: `manual_rubric`, `trained_model`, or `engine`
- `profile`: active manual profile metadata (`profile_id`, hashes, reason)
- `policy`: matcher bundle/policy/scorecard hashes when evaluated

Decision fields:

- `action`: `take` / `skip` / `watch`
- `reason_codes`: canonical list from `engines/events/reason_codes.py`
- `primary_reason`: one canonical code
- `scores`: playbook axis score map, `total`, `max`, `min_total`,
  `rank_score`, `rank_source`, or raw manual score fields for legacy/no-playbook
- `manual_probability`, `probability_band` (one of the canonical v2 ids:
  `below_breakeven`, `edge_low_1`, `edge_low_2`, `edge_low_3`,
  `edge_moderate_1`, `edge_moderate_2`, `edge_high_1`, `edge_high_2`, or
  `unknown`) - canonical 8-band vocabulary; the old 5-point bucket is removed
- `playbook`: id, status, confidence, decision, eligible, conviction, band,
  admission, cap, probability estimate/source, risk_expectancy, scorecard
  (axis components/total/effective score/offset), policy hashes
- `model_opinion`: card model opinions plus playbook probability/source
- `process_compliance`: reason/context/playbook/clear-winner checks
- `candidate_rank`, `clear_winner`, `signal_conflict`
- `context_card`: full trigger-time context card when recorded
- `model_receipt`: optional generic model receipt for trained packages
  (`model_id`, `version`, `target`, `probability`, `rank_score`,
  `feature_schema_version`, `calibration`, `threshold`, `attribution`);
  v5 packages populate it on candidate ledger, decision journal, signal
  context, and paper/blitz trade `signal_context`
- `operator_note`: optional free text

Outcome fields are `null` at decision time. Labels add:

```json
{
  "decision_id": "...",
  "expiry_seconds": 60,
  "label_timestamp": 0.0,
  "label_expiry": 0.0,
  "price": 0.0,
  "delta_price": 0.0,
  "win": true,
  "outcome": "win | loss | draw",
  "missing": false
}
```

---

## Causality and leakage rules

- Decision-time fields never include outcome, label, future price, or future
  tick information.
- Labels are resolved only when the first tick at/after `timestamp + 60s`
  arrives within the grace window; otherwise the label is written as missing.
- Replay hides labels until after the operator action is captured.
- Training splits are chronological by UTC day/session; random splits are
  forbidden.
- Joining decisions to candidate cards uses `(asset, rounded timestamp, event_id,
  reading, direction)` and must not join labels into features.
- Probability bands carry the admission meaning too: `below_breakeven`/`unknown`
  deny manual candidates, `edge_low_1..3` are fixed stake only, and
  `edge_moderate_1`/`edge_moderate_2`/`edge_high_1`/`edge_high_2` allow dynamic
  caps 1.25/1.5/1.75/2.0. Do not reinterpret a band as an amplified stake
  without checking the band cap.

---

## Learning-loop analysis

The minimal comparison matrix is:

| Quadrant | Meaning |
|---|---|
| `both_take` | manual take and model probability >= threshold |
| `manual_only` | manual take, model below threshold |
| `model_only` | manual skip/watch, model above threshold |
| `both_skip` | both decline |

`tools manual compare` reports n/wins/losses/win rate/EV per quadrant.
`tools manual journal` reports reason-code counts and outcomes by primary
reason and probability band. `tools manual dataset` exports the joined rows
for v5 training/ranking experiments. Journal summaries group by
`probability_band` (`by_probability_band`).

---

## Validation rules

1. Reason codes are normalized to the canonical taxonomy; unknown codes are
   dropped, not silently stored.
2. A decision with missing direction keeps null label fields; no outcome is
   inferred.
3. Ties (`delta_price == 0`) are `draw`, never mapped to win/loss.
4. Missing labels are written when the journal closes; they are never zero-filled.
5. Decision journal files remain under `data/` (gitignored); only code and
   documentation are tracked.

---

## Related Documentation

- [Manual Mode and Decision Journal](../system/23_MANUAL_MODE_AND_DECISION_JOURNAL.md)
- [V5 Model Build Playbook](../system/24_V5_MODEL_BUILD_PLAYBOOK.md)
- [Model Inputs](09_MODEL_INPUTS.md)
- [Labels, Payouts, and EV](06_LABELS_PAYOUTS_AND_EV.md)
