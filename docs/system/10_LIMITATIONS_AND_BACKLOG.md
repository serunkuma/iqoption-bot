# Limitations and Backlog

Status: Current

> What does not work, what is unverified, and what to fix first. A limitation listed here is a known gap, not an excuse.

---

## Hard Limitations

| Limitation | Consequence |
|---|---|
| Live has no loss cap | The owner chose it; the persistent day ledger (now with a `by_asset` breakdown) is the only daily record. A bad run can exhaust the account |
| No validated IQ-trained artifact | v0 (US2000 5s) scored 53.87% on the Dec 11 holdout at the 53.76% gate - inside noise, AUC 0.53. It is a candidate for paper testing, not an edge |
| 5s bars are structure, not ticks | The event corpus expands broker bars to ohlc4 points; it cannot show intrabar path or real tick density. Live ticks are collected separately |
| Live tick corpus is fresh | `data/ticks` starts when a lane first runs; nothing before that can be recovered |
| One chart per lane | The page only streams `candle-generated` for the chart that is open, so every traded asset needs its own tab and every lane idles when its chart is closed |
| Session-bound instruments | The `-op` / `:N` family only streams during exchange hours; use an `-OTC` twin outside the session |
| Provisional tick sizes | A new lane's tick size must be measured from its own live ticks (`data/ticks/{asset}`); the calibration is a bin floor, so a wrong value quietly distorts tick profiles |
| Concurrent positions unobserved | Five simultaneous Blitz positions on one login has never been exercised, and the live `positions` reply has not been captured with an open entry |
| Frame semantics partly unverified | Tick cadence and completeness are approximate |
| No demonstrated edge | Every metric so far is a baseline or a wiring check |

---

## Documentation Debt

- None currently blocking; the checker enforces status labels, links, reachability, and stale references.

---

## Capability Backlog

| Item | Priority | Blocked by |
|---|---|---|
| Accumulate live ticks long enough for a trained event package | critical | nothing (runs now write `data/ticks`) |
| Measure the real tick quantum for any new asset | high | one paper run to populate `data/ticks/{asset}` |
| IQ-trained artifact cleared on held-out live ticks (B4) | high | enough tick sessions, evaluation |
| Live demo parity report across many sessions | high | this execution pass |
| Daily loss / session caps | medium | explicit risk decision |
| Per-asset engine and package per lane | medium | one trained package per asset |
| Real-money path | blocked | validation gate, risk manager, explicit review |

---

## Known Unknowns

| Unknown | Resolved by |
|---|---|
| Whether a background tab keeps streaming while unfocused | `runner.py asset-discover` with every chart open |
| Whether the broker rejects a duplicate `request_id` | never rely on it; routing sends to one tab |
| Whether the broker allows several simultaneous positions on one balance | first multi-lane demo session |
| Blitz availability and payout distribution per asset | `tools trade quote --asset <symbol>` |
| Whether profile features carry information on OTC | B4 evaluation |
| Rows per day at a useful threshold | B2 after collection |

---

## Deliberate Non-Goals

- Martingale or loss recovery.
- Training in this repository via the donor's trainer.
- Higher-timeframe strategies.
- Portfolio-level risk sizing (exposure is capped, not sized).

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
