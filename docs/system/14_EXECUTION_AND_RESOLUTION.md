# Execution and Resolution

Status: Current

> Three adapters, one signal contract. `mode: paper` simulates locally;
> `mode: demo` places Blitz orders on the demo balance; `mode: live` places real
> orders on the pinned account. All broker lanes settle from the broker's own
> close event. Live has no loss cap.

---

## The Adapter Contract

`engines/execution/base.py` defines one async protocol:

```text
start()
on_signal(signal, tick_time, price) -> TradeRecord | None
on_tick(tick_time, price)           -> Settlement | None
close(tick_time)                    -> Settlement | None
```

The runner builds the adapter from `settings.mode`:

| Mode | Adapter | Settlement source |
|---|---|---|
| `paper` | `PaperExecutionEngine` | first local tick at/after expiry |
| `demo` | `BlitzExecutionEngine` | broker `position-changed` (`win` / `loose`) |

Both write the same `TradeRecord` shape to `trades.jsonl`; `mode` distinguishes
them. No paper outcome is ever promoted to a broker outcome.

---

## Paper Lane

`engines/execution/paper.py`

### Opening

`on_signal` opens only when all hold:

| Gate | Rule |
|---|---|
| No open trade | `max_open_trades = 1` |
| Direction | `CALL` or `PUT` |
| Signal fresh | `tick_time < signal_expires_at`, when set |
| Payout known | `execution.payout > 0` |

Entry is the current normalized tick; the signal price is recorded separately.

### Settlement

| Case | Outcome | Profit |
|---|---|---|
| Exit price == entry | `draw` | `0` |
| `CALL` and exit > entry | `win` | `stake × payout` |
| `CALL` and exit < entry | `loss` | `−stake` |
| `PUT` and exit < entry | `win` | `stake × payout` |
| `PUT` and exit > entry | `loss` | `−stake` |

A first tick later than `settlement_grace_seconds` writes `late_estimate` with
`late_seconds`. An open trade at shutdown is `unresolved`.

---

## Demo Broker Lane

`engines/execution/blitz.py` over `IQClient`.

### Startup

1. Sync broker time.
2. Read the configured balance: the demo balance in demo mode; the exact `execution.live_balance_id` in live mode. A wrong type is refused.
3. Quote the payout; below `execution.min_payout` the lane refuses to start.
4. Ask for open positions. A position on the configured asset is **adopted**:
   its option id is parsed from `external_id` / the nested raw event, its
   settlement task starts, and no new order is allowed until it closes. An
   unidentifiable position halts the lane instead of trading blind.
5. Start a payout refresh task (`execution.payout_refresh_seconds`).

### Opening

`on_signal` checks, in order: no open/adopted trade, not halted, signal not
expired, duration ≥ 30 s, payout ≥ floor, cooldown, kill switch, balance type/floor.

It journals `order_intent`, then calls `IQClient.buy(...)` exactly once with
`min_payout` set to the effective floor. A `PayoutBelowFloor`, `Rejected`, or
`CapExceeded` is journalled and skipped. A `Timeout` or `NotConnected` halts the
lane because a live position may exist; it is never resent.

The broker returns an `Order` with `option_id`, `request_id`, `created`,
`expiry`, `open_price`, and `payout`. The trade records the broker fill, not the
signal price.

### Settlement

A background task waits for `position-changed` by option id. The mapping is:

| Broker result | Outcome | Profit |
|---|---|---|
| `win` | `win` | `profit_amount − amount` |
| `loose` | `loss` | `−amount` |
| `draw` / `equal` | `draw` | broker net |
| anything else | `unknown` | broker net, never a win |

`expiration_value` is recorded as the exit price. A missing settlement within the
contract plus `execution.settlement_timeout_seconds` writes `unresolved_broker`
and halts; no outcome is invented.

The tick loop keeps running while the settlement task waits; `on_tick` drains
completed settlements so the runner stays tick-driven.

### Shutdown

`close()` cancels payout polling and **waits** for an open broker trade to
settle, bounded by the contract plus `execution.shutdown_settle_seconds`. If the
broker still has not closed it, the trade is written `unresolved_broker` and the
operator must reconcile with `tools trade positions`.

---

## Guards

| Guard | Paper | Demo broker |
|---|---|---|
| One open trade | yes | yes, plus the broker's own one-position check |
| Fixed stake | yes | yes |
| Payout floor | settings payout | live quote ≥ `execution.min_payout` |
| Kill switch | not needed | `execution.kill_switch_path`, checked per order |
| Journal before send | not needed | client intent, fsynced before the frame |
| No retry | n/a | a timeout halts; a rate refusal corrects once only if still above the floor |
| Reconcile on start | not needed | adopt or halt |
| Session/loss caps | none | none (deliberate first-lane default) |

---

## Expiry

The broker sets `exp = created + expiration_size`; the `expired` field sent in
the frame is advisory. The broker order's `expiry` is the authoritative record.
Paper uses `entry + duration`, which matches the broker only when the local
entry and the broker `created` share a second.

---

## Related Documentation

- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [Logging and Reporting](22_LOGGING_AND_REPORTING.md)
- [IQ Option API](19_IQ_OPTION_API.md)
- [Interfaces](04_INTERFACES.md)
- [Labels, Payouts, and EV](../data/06_LABELS_PAYOUTS_AND_EV.md)

---

*Last updated: 2026-12-14*
