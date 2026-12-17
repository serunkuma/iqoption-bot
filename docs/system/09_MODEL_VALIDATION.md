# Model Validation

Status: Planning

> The gate an IQ-trained artifact must pass before it is allowed to touch the demo account, and the stricter gate before any real-money path exists.

---

## The Gate in One Sentence

> An artifact may drive demo orders only when it validates against its manifest, its paper parity is measured over a meaningful sample, and the execution layer has fixed stake, one open position, a payout floor, a kill switch, and reconcile-on-start.

The demo/live execution controls exist; the artifact and parity gates do not. Schema 5 accounts are explicit: `demo` uses paper-scope packages; `live1` uses live-scope packages and runs without a confirmation flag by owner decision. Four live-scope manifests (gold, SPX, oil, DXY) were promoted by owner authorization from synthetic holdout evidence only; their promotion is a policy pin, not validation evidence. Manual mode adds a hard probability-band admission gate (v2 canonical 8 bands: `below_breakeven`/unknown deny, `edge_low_1..3` fixed stake only, dynamic caps 1.25/1.5/1.75/2.0 at `edge_moderate_1`/`edge_moderate_2`/`edge_high_1`/`edge_high_2`) using the pinned profile's asset-specific calibration block, but does not by itself satisfy this gate. Feasible v2 manual profiles are written only by discovery-only `tools manual search-profiles` under `config/manual/{asset}/` and validated once read-only on holdout/live; writing a profile is not promotion, and no manual profile is pinned in `settings.json`.

---

## Stages

| Stage | Who submits | Requirement | Status |
|---|---|---|---|
| Valid artifact | training | manifest pins match the engine and feature schema | planned |
| Paper parity | paper lane | ≥50 paper trades with recorded outcomes | planned |
| Demo eligible | review | parity report, fixed stake, one open, payout floor, kill switch, reconcile | execution built; artifact/parity pending |
| Live eligible | review | demo evidence + risk layer + audit trail | not built |

A configured runtime path is a deliberate pin, never an automatic promotion.

---

## Artifact Validity

All must hold or the lane fails closed:

1. Manifest parses and matches `iq-artifact-v1`.
2. `asset` matches the configured label.
3. `feature_schema` matches the engine's schema.
4. `engine_source` matches the engine build the artifact was trained against.
5. `promotion_scope` is at least `paper`.
6. The model loads and scores a reference row.

A missing or mismatched artifact is an explicit diagnostic, never a silent fallback.

---

## Paper Parity

The paper lane settles on local ticks; the broker settles on its own clock. They will disagree sometimes. Measure it:

| Metric | Definition |
|---|---|
| Direction agreement | same CALL/PUT decision |
| Settlement agreement | same win/loss outcome |
| Boundary disagreement | expiry differs from the Blitz boundary |
| Price disagreement | entry or exit differs beyond tolerance |

A high disagreement rate means the paper lane is not a faithful proxy, and demo results cannot be predicted from paper results.

---

## Evidence Standard

| Claim | Required evidence |
|---|---|
| "The model wins more than breakeven" | held-out win rate above `1/(1+payout)` with a confidence interval |
| "The model is calibrated" | reliability table, not a single Brier number |
| "It is not noise" | fold-level consistency, not one aggregate |
| "It generalizes" | evaluation rows the model never saw |

Accuracy and AUC are never presented as profitability.

---

## Automatic Rejection Conditions

- Fewer rows than the configured minimum.
- A fold with no evaluation rows.
- Non-increasing calibration fit.
- Win rate at or below breakeven.
- Artifact/manifest mismatch.
- Metric computed on training rows.

---

## Separate Concerns

| Question | Owner |
|---|---|
| Is the model honest? | this gate |
| Can the broker path be trusted? | [IQ Option API](19_IQ_OPTION_API.md) caps and reconcile |
| Is the risk acceptable? | execution caps, not the model |

A good model with a broken execution layer loses money faster.

---

## Related Documentation

- [ML Pipeline](08_ML_PIPELINE.md)
- [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md)
- [Event Model Artifact](12_MODEL_SUITE.md)
- [Security and Safety](06_SECURITY.md)

---

*Last updated: 2026-12-12*
