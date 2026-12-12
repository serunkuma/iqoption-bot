# Execution and Resolution

Status: Current

> Paper execution today: one fixed-stake trade, local-tick settlement, explicit outcomes. Broker execution is planned and adds a settlement channel; it will not reuse local-tick settlement as truth.

---

## Paper Execution (runnable)

Source: `iqoption_bot/engines/execution/paper.py`.

### Opening

`on_signal` opens a trade only when all hold:

| Gate | Rule |
|---|---|
| No open trade | `max_open_trades = 1` |
| Direction | `CALL` or `PUT` |
| Signal fresh | `tick_time < signal_expires_at`, when set |
| Payout known | `execution.payout > 0` |

Entry price is the **current normalized tick**, not the signal's event price. The signal price is recorded separately in `signal_context`.

### Settlement

`on_tick` settles when a tick arrives at or after expiry:

| Case | Outcome | Profit |
|---|---|---|
| Exit price == entry | `draw` | `0` |
| `CALL` and exit > entry | `win` | `stake × payout` |
| `CALL` and exit < entry | `loss` | `−stake` |
| `PUT` and exit < entry | `win` | `stake × payout` |
| `PUT` and exit > entry | `loss` | `−stake` |

If the first tick after expiry is later than `settlement_grace_seconds`, the trade is written as `late_estimate` with `late_seconds` recorded.

### Shutdown

An open trade at shutdown is written `unresolved`. No outcome is invented.

---

## Journal

Each event appends one row to `trades.jsonl` with `event` set to `open`, `settlement`, or `unresolved`. The row includes trade id, asset, direction, signal entry, actual entry, entry time, expiry, stake, payout, exit, outcome, profit, settlement source, and signal context.

---

## The Settlement Asymmetry

Paper settles on the first local tick at/after expiry. A Blitz round expires on the **wall-clock minute boundary**, so an entry at `12:30:45` expires at `12:31:00` — not `12:31:45`.

Current paper behaviour computes `expiry = entry_tick_time + duration`. For Blitz that is a different instant, and the exit price differs materially. This is recorded as a known inconsistency to fix before broker parity is measured. See [Limitations and Backlog](10_LIMITATIONS_AND_BACKLOG.md).

---

## Broker Execution (planned)

```text
signal -> iqoption_api.trade.buy(asset, amount, direction, demo=True)
       -> journal intent (fsync) -> send once -> confirm by id or position event
       -> settle from broker close events
       -> local tick comparison recorded as a shadow estimate only
```

Differences from paper, by design:

| Concern | Paper | Broker |
|---|---|---|
| Order send | none | exactly once, never retried |
| Expiry | `entry + duration` | quote-derived minute boundary |
| Settlement | local tick | broker close event |
| Duplicate risk | none | real money |
| Recovery | journal only | reconcile open positions on start |

The `ExecutionEngine` protocol gains a settlement channel; `on_tick` stops being the source of truth for a broker adapter.

---

## Guards

| Guard | Paper | Broker |
|---|---|---|
| One open trade | yes | yes |
| Fixed stake | yes | yes, plus caps |
| Cooldown | supported in settings | supported |
| Kill switch | not needed | required |
| Journal before send | not needed | required |
| Reconcile on start | not needed | required |

---

## Related Documentation

- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [IQ Option API](19_IQ_OPTION_API.md)
- [Interfaces](04_INTERFACES.md)
- [Labels, Payouts, and EV](../data/06_LABELS_PAYOUTS_AND_EV.md)

---

*Last updated: 2026-12-12*
