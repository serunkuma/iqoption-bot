# System Documentation — "How"

Status: Current

> Documents in this folder define the system's architecture, components, configuration, and operations — how the pieces fit together.

---

## What Goes Here

This category answers **"how does the system work?"**.

| Type | Example in this project |
|---|---|
| Architecture overview | Extension → bridge → subscription → Data Engine → Signal Engine → execution |
| Component specs | Receiver, feed, event runtime, paper execution |
| Configuration reference | `settings.json` schema and validation |
| Interface docs | Browser-to-bridge socket, tick subscription contracts, the broker API |
| Testing strategy | What the runnable suite covers and what it does not |
| Validation gate | When a model may touch demo or live |

---

## Numbering Convention

```text
system/
├── README.md
├── 01_OVERVIEW.md                 ← Current system and scope
├── 02_COMPONENTS.md               ← Component responsibilities and wiring
├── 03_CONFIGURATION.md            ← settings.json schema and validation
├── 04_INTERFACES.md               ← External and internal contracts
├── 05_TESTING.md                  ← Test strategy and coverage gaps
├── 06_SECURITY.md                 ← Secrets and trading safety
├── 07_DATA_PIPELINE.md            ← Tick ingress to dataset
├── 08_ML_PIPELINE.md              ← IQ-owned event model (Planning)
├── 09_MODEL_VALIDATION.md         ← Validation gate (Planning)
├── 10_LIMITATIONS_AND_BACKLOG.md  ← Gaps and prioritised improvements
├── 11_RUNTIME_AND_ENTRYPOINT.md   ← runner.py commands and wiring
├── 12_MODEL_SUITE.md              ← Event model artifact (Planning)
├── 13_SIGNAL_ROUTER.md            ← Historical: removed EV router
├── 14_EXECUTION_AND_RESOLUTION.md ← Paper now, broker settlement next
├── 15_REPORTS_AND_DIAGNOSTICS.md  ← Historical: removed report bundle
├── 16_STREAMING_RUNTIME_AND_STORE.md ← Historical: removed streaming store
├── 18_PAPER_RUNTIME_AND_ENGINES.md ← The runnable lane end to end
├── 19_IQ_OPTION_API.md            ← Broker bridge, tick subscriptions, Blitz orders
├── 20_IQ_MODEL_OWNERSHIP.md       ← IQ data, labels, artifacts (Planning)
├── 21_SIGNAL_ENGINES.md           ← The two exclusive engines and the lane switch
├── 22_LOGGING_AND_REPORTING.md    ← Events, run log, report, reconciliation
└── 25_V5_TRAINED_MODE_OPERATOR_MANUAL.md ← V5 wiring, record map, trade review
```

A doc that describes removed code is `Historical`, never `Current`.

---

## Key Principles

- **Diagrams required** — every architecture overview includes a flow diagram.
- **Component boundaries explicit** — each component states its inputs, outputs, and owner.
- **Configuration cross-referenced** — every setting links to its validation rule.
- **Error states documented** — every interface doc lists failure modes and recovery.
- **Status labels mandatory** — `Current`, `Planning`, or `Historical`.
- **`Current` means runnable today** — enforced by `tools/check_docs.py`.
- **Copy-paste ready** — commands use the virtual environment path in full.

---

## Relationship to Other Categories

```text
docs/concepts/  ──►  "Why" — philosophy and rationale
docs/data/      ──►  "What" — contracts, formulas, provenance
docs/system/    ──►  "How" — architecture, components, operations  ← you are here
docs/planning/  ──►  "Next" — milestones and acceptance
```

---

## Doc Template

```markdown
# Document Title

Status: Current

> One-sentence purpose and scope.

---

## ...
Main body: tables, diagrams, code blocks.

## Related Documentation
- ...

---

*Last updated: YYYY-MM-DD*
```

---

## Related

- [Concepts guide](../concepts/README.md)
- [Data guide](../data/README.md)
- [Agent Guide](../../AGENTS.md)

---

*Last updated: 2026-12-12*
