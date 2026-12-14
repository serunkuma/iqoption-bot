# Event Model Artifact

Status: Planning

> One artifact per asset: a calibrated binary event filter for Blitz rounds, plus a manifest that pins everything it depends on. This replaces the removed four-horizon model suite.

---

## Why One Model

The removed design trained four per-horizon classifiers because payouts and noise differed by expiry. Blitz removes that problem: every round expires at `created + expiration_size`. Horizon selection disappears, so one binary model and one payout are enough.

---

## What It Predicts

```text
candidate event + context  ->  P(win at this payout)
```

Used as a filter: take the event, or skip it. Direction comes from the candidate, not the model.

---

## Artifact Layout

```text
data/signal_models/BTCUSD_otc/{version}/
├── model.joblib
├── manifest.json
└── reliability.json
```

`{version}` is immutable. A new fit is a new directory; nothing is overwritten in place.

---

## Manifest

```json
{
  "format": "iq-artifact-v1",
  "asset": "BTCUSD_otc",
  "label_version": "iq-labels-v1",
  "feature_schema": "2.0.0",
  "engine": "cycle_driven",
  "engine_source": "absorbed:2026-12-14",
  "trained_at": "2026-12-14T00:00:00Z",
  "rows": 0,
  "features": ["..."],
  "split": {"policy": "purged_walk_forward", "purge_seconds": 180, "embargo_seconds": 0},
  "calibration": "isotonic",
  "promotion_scope": "paper",
  "metrics": {}
}
```

Load rules: format, asset, engine, and schema must match; `promotion_scope` must be at least `paper`. A mismatch fails closed.

---

## Reliability

`reliability.json` stores the held-out calibration table:

| Bin | Predicted mean | Observed rate | Count |
|---|---|---|---|
| 0.50–0.55 | … | … | … |

A single Brier score is not evidence of calibration; the table is.

---

## No Auto-Promotion

Training writes a new versioned directory. The configured runtime path is a deliberate pin. Nothing copies a fresh artifact into the live path automatically.

---

## Versioning Rules

1. Changing the feature set changes `feature_schema` and invalidates old artifacts.
2. Changing the label definition changes `label_version`.
3. Changing the manifest shape changes `format`.
4. Changing an engine's decision rule or feature builder changes `engine_source` and invalidates old artifacts.

That last rule is intentional: a silently changed engine with an old model is worse than no model.

---

## Related Documentation

- [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md)
- [ML Pipeline](08_ML_PIPELINE.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [Model Inputs](../data/09_MODEL_INPUTS.md)

---

*Last updated: 2026-12-12*
