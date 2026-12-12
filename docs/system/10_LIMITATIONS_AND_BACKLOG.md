# Limitations and Backlog

Status: Current

> What does not work, what is unverified, and what to fix first. A limitation listed here is a known gap, not an excuse.

---

## Hard Limitations

| Limitation | Consequence |
|---|---|
| No broker order execution | The system cannot place a trade |
| No kill switch or complete risk manager | A live path is unsafe by construction |
| No IQ-trained artifact | The lane depends on a pre-existing trained-mode package |
| No dataset store | Tick history is run-scoped and prunable |
| Historical ticks cannot be backfilled | Training data starts when collection starts |
| Single instrument | No rotation or portfolio behaviour |
| Frame semantics unverified | Tick cadence and completeness unknown |
| No demonstrated edge | Every metric so far is a smoke test |

---

## Documentation Debt

- 16 test modules still import the removed `engine/` package and fail at import. Scheduled for deletion in A0.
- The orphaned root TOML configuration file is still present; nothing reads it.
- `asset.pocket_asset` is a misleading key name; rename to `asset.symbol` is scheduled.
- `docs/planning.md`, the phase plans, and the research notes are Historical and describe the removed design.

---

## Capability Backlog

| Item | Priority | Blocked by |
|---|---|---|
| Dataset store (B1) | critical | nothing |
| Manual-mode bridge (A0) | critical | nothing |
| Extension send path (A2) | high | A0 |
| History probe (A3) | high | A2 |
| History client (A4) | high | A3 |
| Assets and quotes (A5) | medium | A2 |
| Blitz demo execution (A6) | medium | A5 |
| Parity report (A7) | medium | A6 |
| First IQ artifact (B4) | medium | B1–B3, enough ticks |
| Kill switch + caps | high | before A6 |
| Reconcile on start | high | before A6 |

---

## Known Unknowns

| Unknown | Resolved by |
|---|---|
| Which frames carry history, and their units | A3 probe |
| Whether a direct socket evicts the browser session | A3 eviction test |
| Maximum history depth and rate limits | A3 probe |
| Whether broker history includes ticks | A3 probe |
| Blitz availability and payout distribution per asset | A5 quotes |
| Whether profile features carry information on OTC | B4 evaluation |
| Rows per day at a useful threshold | B2 after collection |

---

## Deliberate Non-Goals

- Multi-asset rotation.
- Martingale or loss recovery.
- Training in this repository via the donor's trainer.
- Higher-timeframe strategies.
- Portfolio-level risk.

---

## Improvement Ordering Rule

Fix data integrity before signal quality, and signal quality before execution speed. A faster path to a wrong decision is a regression.

---

## Related Documentation

- [Active Build Plan](../planning/active-build-plan.md)
- [Testing Strategy](05_TESTING.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [Broker History](../data/10_BROKER_HISTORY.md)

---

*Last updated: 2026-12-12*
