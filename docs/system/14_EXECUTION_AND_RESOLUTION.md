# Execution and Resolution

Status: Current

> Three adapters, one signal contract, one lane per asset. `mode: paper` simulates
> locally; `mode: demo` places Blitz orders on the demo balance; `mode: live` places
> real orders on the pinned account. All broker lanes settle from the broker's own
> close event. Live has no loss cap.

---

## Lanes and the Portfolio

A run is a set of **lanes**, one per configured asset. Each lane owns a tick
subscription, a signal runtime, an observation grid, and one execution engine. The
account is shared:

`engines/execution/portfolio.py::Portfolio` holds the single `ExecutionGuard`, the
open-trade registry, and the live day ledger. It refuses a trade when the asset
already holds `max_open_trades_per_asset` positions or the account already holds
`max_open_trades`. Because the guard is one object, a halt caused by any lane — kill
switch, unconfirmed order, settlement timeout — stops every lane.

An order frame is sent to **one** extension client: the tab whose chart streams that
`active_id`. With five charts open, a broadcast would inject the same order into all
five pages.

---

## The Adapter Contract

`engines/execution/base.py` defines one async protocol:

```text
start()
on_signal(signal, tick_time, price) -> TradeRecord | None
on_tick(tick_time, price)           -> Settlement | None
close(tick_time)                    -> Settlement | None
```

The runner builds the adapter from the account kind and runtime modifier (`--paper`, `--signal-only`, normal):

| Mode | Adapter | Settlement source |
|---|---|---|
| `paper` | `PaperExecutionEngine` | first local tick at/after expiry |
| `demo` | `BlitzExecutionEngine` | broker `position-changed` (`win` / `loose`), reconciled from closed `history-positions` on a miss |
| `live` | `BlitzExecutionEngine` (real balance) | broker `position-changed`, reconciled from closed `history-positions` on a miss |

Both write the same `TradeRecord` shape to `trades.jsonl`; `mode` distinguishes
them. No paper outcome is ever promoted to a broker outcome.

---

## Paper Lane

`engines/execution/paper.py`

### Opening

`on_signal` opens only when all hold:

| Gate | Rule |
|---|---|
| No open trade on this asset | `max_open_trades_per_asset`, default `1` |
| Account has room | `max_open_trades` across all lanes |
| Direction | `CALL` or `PUT` |
| Signal fresh | `tick_time < signal_expires_at`, when set |
| Payout known | `execution.payout > 0`, or the lane's own `payout` |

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
2. Read the configured balance: `accounts.<name>.balance_id`; a demo account reads the demo balance, a live account the exact pinned real balance id. A wrong type is refused.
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
| `draw` / `equal` / `tie` | `draw` | broker net |
| anything else | `unknown` | broker net, never a win |

`expiration_value` is recorded as the exit price. A pushed settlement frame can
be lost if the page socket or network stalls across expiry. After expiry plus a
15-second grace with no push, the engine queries the broker's closed
`history-positions` by option id (`IQClient.reconcile_settlement()`); a matched
closed row settles the trade normally with `settlement_source
= "broker_reconcile"` and does not halt. The history query is retried at the
final timeout. Only if both the push and reconciliation miss is the trade written
`unresolved_broker` and the account halted; no outcome is invented.

`_halt()` is idempotent: repeated heartbeat propagation of the same account halt
does not re-emit `[HALT]`. Unresolved completions are counted separately from
settlements in status counters.

The daemon-hosted account coordinator survives runner restarts, so each runner
startup calls the coordinator `start_run` operation after settings `configure`
and before lanes start. When the account is flat (`open_trades` and
`pending_orders` empty), the run ID is new, and no other runner is active on the
port, `start_run` clears a previous run's account/lane halts and in-memory
session guard counters, then re-checks the kill-switch file (`kill_switch`
re-halts immediately). Same-run halts and `reconfigure()` halts are preserved.
Coordinator state records halt provenance (`halt_scope`, `halt_reason`,
`halt_source`, `halted_by_run_id`, `halted_at`), surfaced in runner heartbeat
payloads; a cleared stale halt emits `[halt_cleared]`.

The tick loop keeps running while the settlement task waits; `on_tick` drains
completed settlements so the runner stays tick-driven. The runner heartbeat also
emits `feed_gap` / `feed_resumed` events when every open lane's tick age crosses
the short gap threshold, and the bridge logs page-socket state changes or a
page socket that stays OPEN without inbound messages.

### Shutdown

`close()` cancels payout polling and **waits** for an open broker trade to
settle, bounded by the contract plus `execution.shutdown_settle_seconds`. If the
broker still has not closed it, the trade is written `unresolved_broker` and the
operator must reconcile with `tools trade positions`.

---

## Guards

| Guard | Paper | Demo broker |
|---|---|---|
| One open trade per asset | yes | yes, plus the broker's own per-asset position check |
| Account-wide trade cap | `max_open_trades` | same, plus the broker's total position count |
| Shared halt | one guard for every lane | same |
| Stake | fixed by default; optional martingale ladder scoped per lane or account (`scope`) | same (ladder max in client cap; current rung must be covered) |
| Payout floor | settings payout | live quote ≥ `execution.min_payout` |
| Kill switch | not needed | `execution.kill_switch_path`, checked per order |
| Journal before send | not needed | client intent, fsynced before the frame |
| No retry | n/a | a timeout halts; a rate refusal corrects once only if still above the floor |
| Reconcile on start | not needed | adopt or halt, per asset |
| Session/loss caps | none | none (deliberate first-lane default) |
| Martingale bust | `on_bust: reset` (default) or `halt` with `halt_scope: lane` (lane only) / `account` (shared guard); `scope: account` shares the ladder across all lanes | same |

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
