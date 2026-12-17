# Model Inputs

Status: Planning

> The feature vector an IQ model consumes is the one its engine computes at inference. The engine is owned; the schema is versioned and pinned.

---

## Why Not a Separate Feature Set

The removed design used a 16-input hand-built vector (`core16-v2`) plus a diagnostic table (`amt-v4`). Those are gone.

The replacement rule is stronger:

> The only valid training features are the ones the active engine computes at inference, at the same schema version.

Training on a reimplementation guarantees train/serve skew: two functions that agree today diverge after any edit.

---

## Where Features Come From

| Layer | Role |
|---|---|
| Data Engine | Tick profiles, candles, market snapshot |
| Signal Engine | Event detection and candidate context |
| Feature builder | The vector attached to a candidate event |

All live in `engines/` and are owned code. A change is a reviewed repository change, and a schema change invalidates artifacts.

| Engine | Feature module | Schema |
|---|---|---|
| `event_driven` | `engines/signal/event_driven/feature_schema.py` | `6.1.0` |
| `event_driven` v5 package | `engines/signal/event_driven/v5_features.py` | `v5.0.0` (180-feature canonical registry) |
| `cycle_driven` | `engines/signal/cycle_driven/features.py` | `2.0.0` |

### V5 feature registry (`v5.0.0`)

The v5 two-model package consumes one canonical causal feature mapping built by
`build_v5_features` identically offline and live. The registry has six blocks:

1. candidate identity (event one-hot, reading, side, trigger level);
2. event/auction geometry (`EventFeatureBuilder` features + optional missing
   indicators);
3. pre-trigger 5-tick path features (shared with the context card path block,
   not duplicated from the card's nested copy);
4. context-card sections (location, auction state, structure, volatility,
   session, with explicit unavailable/unclear categories);
5. 180s tick walk plus direction-aware walk evidence;
6. neutral structural playbook/scorecard features (matched family one-hots,
   scorecard axis/total scores, veto count, decision one-hot) from the
   hash-pinned v2 bundle and matcher policy.

Manual/model opinions, manual profile probabilities/family offsets, labels, and
future outcomes are excluded. Package metadata pins the ordered feature subset
used, per-feature medians for missing values, and the feature schema version.
Every value is quantized to 10 decimals so offline replay and live serving
compare byte-for-byte.

---

## The Pin

An artifact records:

| Field | Meaning |
|---|---|
| `feature_schema` | Engine feature schema version |
| `filter_schema` | Event filter schema version (event engine only) |
| `engine_source` | Absorption record and date the engine was trained against |

A mismatch invalidates the artifact and the lane fails closed.

---

## What a Training Row Holds

| Field | Note |
|---|---|
| `event_time_ms` | When the engine evaluated the candidate |
| `asset` | |
| `features` | The pinned vector, in schema order |
| `feature_schema` | Copied per row for audit |
| `direction` | Candidate direction |
| `payout` | Quoted at entry |
| `expiry_ms` | Blitz boundary |
| `outcome` | `win` / `loss` / `draw` / `excluded` |

---

## Causality

Every feature must be computable from data available at or before `event_time_ms`.

Forbidden:

- The forming candle.
- Any aggregate that includes a later tick.
- A normalisation constant fitted on the full dataset (fit per fold, or use a causal statistic).

---

## Normalization

Prefer scale-free inputs (ratios, distances in ticks, ranks). Raw price levels make a model asset- and price-scale-dependent, and IQ trades a single asset whose price level drifts over time.

---

## Versioning Rule

Changing the feature set means changing `feature_schema`. That invalidates every artifact and forces a retrain. This is intentional: a silent feature change is the most expensive bug in this project.

---

## Related Documentation

- [Event Model Artifact](../system/12_MODEL_SUITE.md)
- [IQ Model Ownership](../system/20_IQ_MODEL_OWNERSHIP.md)
- [ML Pipeline](../system/08_ML_PIPELINE.md)
- [Donor Absorption Record](../reference/DONOR_ABSORPTION.md)

---

*Last updated: 2026-12-14*
