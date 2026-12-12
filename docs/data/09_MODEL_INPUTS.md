# Model Inputs

Status: Planning

> The feature vector an IQ model will consume is the one the vendored engine already computes at inference. IQ pins its version; it does not reimplement it.

---

## Why Not a Separate Feature Set

The removed design used a 16-input hand-built vector (`core16-v2`) plus a diagnostic table (`amt-v4`). Those are gone.

The replacement rule is stronger:

> The only valid training features are the ones the vendored engine computes at inference, at the same version.

Training on a reimplementation guarantees train/serve skew: two functions that agree today diverge after any edit.

---

## Where Features Come From

| Layer | Role |
|---|---|
| Data Engine | Tick profiles, candles, market snapshot |
| Signal Engine | Event detection and candidate context |
| Feature builder | The vector attached to a candidate event |

All live in `pocket_core/` and are imported, never edited. IQ calls them through the runtime adapter.

---

## The Pin

An artifact records:

| Field | Meaning |
|---|---|
| `feature_schema` | Vendored feature schema version (currently `5.0.0`) |
| `filter_schema` | Vendored filter schema version (currently `1.0.0`) |
| `vendored_engine_commit` | The synced snapshot commit |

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
- [Vendored Engine Sync](../system/17_POCKET_CORE_SYNC.md)

---

*Last updated: 2026-12-12*
