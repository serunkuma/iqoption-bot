# Limitations and Backlog

Status: Current

> What does not work, what is unverified, and what to fix first. A limitation listed here is a known gap, not an excuse.

---

## Hard Limitations

| Limitation | Consequence |
|---|---|
| Live has no loss cap | The owner chose it; the persistent day ledger is the only daily record. A bad run can exhaust the account |
| No validated IQ-trained artifact | v0 (US2000 5s) scored 53.87% on the Dec 11 holdout at the 53.76% gate - inside noise, AUC 0.53. It is a candidate for paper testing, not an edge |
| 5s bars are structure, not ticks | The event corpus expands broker bars to ohlc4 points; it cannot show intrabar path or real tick density. Live ticks are collected separately |
| Live tick corpus is fresh | `data/ticks` starts when a lane first runs; nothing before that can be recovered |
| Single instrument | No rotation or portfolio behaviour |
| Frame semantics partly unverified | Tick cadence and completeness are approximate; the live `positions` shape with an open entry is not fully captured |
| No demonstrated edge | Every metric so far is a baseline or a wiring check |

---

## Documentation Debt

- None currently blocking; the checker enforces status labels, links, reachability, and stale references.

---

## Capability Backlog

| Item | Priority | Blocked by |
|---|---|---|
| Accumulate live ticks long enough for a trained event package | critical | nothing (runs now write `data/ticks`) |
| IQ-trained artifact cleared on held-out live ticks (B4) | high | enough tick sessions, evaluation |
| Live demo parity report across many sessions | high | this execution pass |
| Daily loss / session caps | medium | explicit risk decision |
| Multi-asset rotation | low | single-instrument proof first |
| Real-money path | blocked | validation gate, risk manager, explicit review |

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
