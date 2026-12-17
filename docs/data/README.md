# Data Documentation — "What"

Status: Current

> Documents in this folder specify data structures, fields, formulas, provenance, and validation rules.

---

## What Goes Here

This category answers **"what is the data, and how is it computed?"**

| Type | Example in this project |
|---|---|
| Wire contracts | Tick envelope, `received_at`, the requested history frames |
| Domain formulas | POC/VAH/VAL, value-area expansion, payout arithmetic |
| Pipeline stages | Tick → candle → profile → candidate event → dataset |
| Validation rules | Price positivity, causal windows, dedupe keys |
| Storage formats | Run journals, dataset partitions, history cache |
| Provenance | `live` versus `broker_seed` |

---

## Numbering Convention

```text
data/
├── README.md
├── 01_TICK_STREAM.md              ← Tick envelope and event semantics
├── 02_ASSET_IDENTITIES.md         ← active_id, names, configured metadata
├── 03_CANDLE_AGGREGATION.md       ← Whole-minute bucketing
├── 04_TPO_VALUE_AREA.md           ← POC/VAH/VAL rules
├── 05_AMT_FEATURE_SPEC.md         ← Historical: removed AMT stack
├── 06_LABELS_PAYOUTS_AND_EV.md    ← Blitz labels and payout math (Planning)
├── 07_TICK_STORE.md               ← Historical: removed batch store
├── 08_SNAPSHOTS_AND_CONTINUITY.md ← Historical: removed sampler
├── 09_MODEL_INPUTS.md             ← Vendored feature schema and pin (Planning)
├── 10_BROKER_HISTORY.md           ← History protocol and provenance (Planning)
└── 11_DATASET_STORE.md            ← Dataset layout and dedupe (Planning)
```

---

## Key Principles

- **Precision over prose** — tables, pseudocode, schemas.
- **Single source of truth** — a field is defined in one place; cross-reference elsewhere.
- **Worked examples** — every calculation includes inputs and expected output.
- **Validation rules explicit** — "must be positive", not "validated".
- **Provenance everywhere** — a row says whether it came from live ticks or broker history.
- **Causality** — anything used at decision time must be computable at decision time.
- **No silent data loss** - distinct broker updates are preserved; duplicate deliveries of the same broker frame are dropped at tick ingress and counted as `duplicate`.

---

## Doc Template

```markdown
# Layer Name

Status: Current

> One-sentence purpose.

---

## Input
Fields, types, sources.

## Output
Fields, types, units.

## Calculation
Pseudocode or formula.

## Validation Rules
Assertions that must hold.

## Related Documentation
```

---

## Related

- [Concepts guide](../concepts/README.md)
- [System guide](../system/README.md)
- [Agent Guide](../../AGENTS.md)

---

*Last updated: 2026-12-12*
