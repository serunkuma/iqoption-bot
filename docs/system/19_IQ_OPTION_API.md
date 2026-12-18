# IQ Option API

Status: Current

> `iqoption_api/` places Blitz orders by driving the Chrome extension's existing WebSocket. Every frame shape is taken from a captured trade.

---

## Why it exists

The extension already speaks the broker protocol and already accepts commands. Placing an order is the same mechanism as fetching candles: build a frame, send it, match the reply.

No broker credentials, no TLS handshake, no second session.

---

## Package layout

```text
iqoption_api/
├── transport.py     extension bridge: ws <bridge.port> (default 8766), send(frame), wait_for(predicate)
├── protocol.py      frame builders and parsers
├── session.py       balance discovery, demo/real selection
├── orders.py        hard limits
├── journal.py       append-only order log, fsync before send
├── client.py        IQClient facade
├── models.py        Balance, Order, Position, Settlement
└── errors.py        typed failures
```

The history tool imports the same `transport.py`, so capture and trading share one bridge.

---

## The order frame

Captured verbatim, then parameterised:

```json
{"name":"sendMessage","request_id":"900001","local_time":0,
 "msg":{"name":"binary-options.open-option","version":"2.0",
        "body":{"user_balance_id":108121381,"active_id":2148,"option_type_id":12,
                "direction":"call","expired":1797167095,"refund_value":0,
                "price":1.0,"value":185164065,"profit_percent":85,
                "expiration_size":30}}}
```

| Field | Rule |
|---|---|
| `option_type_id` | `12` — Blitz |
| `price` | stake |
| `value` | reference price × 1 000 000; the broker fills at its own price |
| `expired` | `server_now + expiration_size − 1` (advisory) |
| `expiration_size` | seconds; **minimum 30** (1, 5, 15, 20, 25, 29 refused; 30, 45, 60 accepted) |
| `profit_percent` | payout percent — **mandatory**; the broker rejects the frame without it |
| `user_balance_id` | demo balance id from `balances` |

### Payout comes from the commission table

`profit_percent` cannot be omitted — the broker answers:

```text
mandatory field OpenOptionRequestV2.ProfitPercent is not found in the json
```

The page gets the number from its own request:

```json
{"msg":{"name":"trading-settings.get-trading-group-params","version":"2.0",
        "body":{"instrument_type":"blitz-option"}}}
```

```json
{"name":"trading-params",
 "msg":{"commissions":[{"active_id":1897,"value":17},
                       {"active_id":2148,"value":15}]}}
```

`value` is the **commission**, so `payout = 100 − commission` (15 → 85).
`IQClient.payout()` performs the request and the conversion, and `buy()` calls it
when no payout is supplied, so `--payout` is optional.

A wrong rate is answered with the real one:

```json
{"name":"option","msg":{
  "message":"The option has not been purchased because of the profit rate change.",
  "result":{"actual_commission":{"active_id":2148,"commission":15}}}}
```

The order never opened, so the client resends once at `100 − commission` and
journals both attempts. A **timeout** is still a hard stop and never resends.

`buy(min_payout=85)` adds a floor: a quoted payout below it raises
`PayoutBelowFloor` before any frame is sent, and a correction below it stops
without a second send. The bot passes the effective floor on every order.

### Confirmed orders and open positions

A confirmed `option` frame becomes an `Order` carrying `request_id`, `option_id`,
`created`, `expiry`, `open_price`, and `payout_percent`. The bot records these as
the broker-side identity of the trade.

`Position` carries `option_id` when the reply exposes `external_id` or the nested
`raw_event`; the bot uses it to adopt a position left open by an earlier run and
wait for that exact settlement. If no option id can be resolved, the lane halts
instead of trading blind.

### The expiry floor is 30 seconds

Every size below 30 was refused with the same message:

```text
Cannot purchase an option (active is suspended)
```

| Size | Result |
|---|---|
| 1, 5, 15, 20, 25, 29 | refused |
| 30, 45, 60 | accepted |

The message is misleading — the asset is trading normally. `--expired-in` ruled
out the `expired` field: a 1-second size sent with a 30-second offset was
refused identically. **A one-second Blitz does not exist on this broker.**

### Expiry is decided by `expiration_size`

Two live orders prove the broker computes the expiry itself:

| Sent `expired` | Reply `created` | Reply `exp` | `exp − created` |
|---|---|---|---|
| `…799` | `1797170740` | `1797170800` | **60** |
| `…879` | `1797170820` | `1797170880` | **60** |

So a slightly stale clock cannot produce a wrong contract length. It still
matters for the audit trail, so the client syncs from the newest `timeSync`
using its *receive* time.

### The reference price

Two frames carry a live price, and the second arrives far more often:

| Frame | Field | Frequency |
|---|---|---|
| `candle-generated` | `close` | once per bar update |
| `candles-generated` | `value` | several per second |

The client takes the newest of either for `active_id` and refuses a price older
than 5 seconds, so a closed chart cannot supply a stale reference.

The reply's `value` is the real fill, and it differs from the reference sent:
`186.361885` was sent, `186.342105` was filled. The reply is authoritative.

---

## Account requests

The client asks for account state instead of waiting for pushed frames — an idle
page never sends `balance-changed`.

| Request | Reply |
|---|---|
| `internal-billing.get-balances` v1.0 | `balances` (list, with `type: 4` for demo) |
| `portfolio.get-positions` v4.0 | `positions` (list) |
| `portfolio.get-history-positions` v2.0 | `history-positions` (closed positions list) |

All are matched by our own `request_id`. Pushed `balance-changed` /
`positions-state` remain as a fallback if the request is refused.

### Closed-history reconciliation

`portfolio.get-history-positions` is sent with `user_id`, `user_balance_id`,
`instrument_types: ["blitz-option"]`, and a `start`/`end` unix-second window.
Each returned `history-positions` row has `external_id` (the option id),
`status: "closed"`, `close_reason`, `close_profit`, `invest`, `close_quote`,
and a nested `raw_event.binary_options_option_changed1` carrying the same
`option_id`, `result`, `profit_amount`, `amount`, and `expiration_value` as a
`position-changed` settlement event.

`IQClient.reconcile_settlement()` queries the trade's creation window, matches
by option id, ignores non-closed rows/non-terminal results, and journals the
settlement with `source: "broker_reconcile"`. The tracked shape fixture is
`tests/fixtures/history_positions_blitz.json`
(sha256 `a2fff7a245db6d093f80e7e3ac1eeb6ca77429d5fa0b172a1b94304de0611d91`,
identifiers sanitized).

---

## Confirmation

| Frame | Meaning |
|---|---|
| `result {success:true}` | acknowledged only — never sufficient |
| `option` (same `request_id`) | authoritative order: id, fill price, expiry, `profit_income` |
| `option` with `msg.message` | **rejection** — no `id`, so it is checked first |
| `position-changed` `result:"opened"` | confirmed open |
| `position-changed` `result:"win"` / `"loose"` | settlement and profit |
| `positions-state` | live PnL — delayed, not used for confirmation |

The broker spells a loss `loose`.

`option.msg.profit_income` is the total return percent: `185` means a `85`
payout. The client reports it as `payout=85%` and journals the fill.

### When confirmation is missed

A reply can be lost while the order is live — that happened once, and the
journal recorded `unconfirmed` while a position was open. The client now asks
the broker what it holds before failing: if a position exists on the
`active_id`, the error names it and says the order will not be resent.

---

## Safety

| Guard | Behaviour |
|---|---|
| Demo only | in demo mode, refuses unless the balance type is 4 |
| One position per asset | asks `portfolio.get-positions` and counts positions on **this** `active_id` |
| Account position cap | the same reply counts every open position against `max_open_positions_total` |
| Command routing | an order frame goes to one client: a connected tab that streams the `active_id` |
| Duplicate tick frames | overlapping tabs are deduplicated at tick ingress by broker `at` per asset |
| Stake cap | `max_stake`, default 1.0 |
| Session cap | `max_trades_per_session` |
| Journal | intent written and fsynced before the frame leaves |
| No retry | a timeout halts; a buy is never resent |
| Rate correction | one resend only after an explicit rate refusal |
| Stale price | a reference older than 5 s is refused |
| Kill switch | `data/trade/KILL` blocks every send |
| Payout floor | `buy(min_payout=...)` refuses a quoted or corrected rate below the floor, before sending |
| Order identity | the returned `Order` carries `request_id`, `option_id`, `created`, `expiry`, and the fill price |
| Position identity | `Position.option_id` is parsed from `external_id` or the nested raw event, so an open position can be adopted |

---

## Commands

```powershell
python -m tools trade balance
python -m tools trade positions
python -m tools trade buy --asset BCHUSD_otc --direction call --dry-run
python -m tools trade buy --asset BCHUSD_otc --direction call --stake 1 --size 30 --watch
python -m tools trade watch --option-id <id>
```

`--dry-run` prints the frame and sends nothing. `--watch` waits for the
settlement in the same run. `--payout` is optional: the default asks the broker
for the live quote.

---

## Investigating a log

`iqoption_api/inspect.py` reads either log shape and pairs each order with the
reply that shares its `request_id` and the settlement that names its
`option_id`. That pairing is where every claim in this document came from.

```powershell
python -m tools trade inspect                     # newest log under data/
python -m tools trade inspect --file <path>
python -m tools trade inspect --names             # frame counts by name
python -m tools trade inspect --grep profit       # search any payload
python -m tools trade inspect --payout            # payout and commission frames
```

`--payout` is how the quote source was found: it surfaces every frame carrying a
payout or commission key, including the `trading-params` reply.

---

## Verified on the demo account

| Order | Direction | Size | Payout | Result |
|---|---|---|---|---|
| `14538502354` | call | 60 s | 85 | `loose` |
| `14538504929` | put | 60 s | 85 | `loose` |
| `14538556254` | call | 30 s | 85 | opened |
| `14538559212` | call | 45 s | 85 | opened |
| `14538570221` | call | 30 s | 85 quoted | `win` +0.85 |
| `14538573843` | put | 30 s | 70 → 85 corrected | `win` +0.85 |
| `14538580199` | call | 30 s | 85 quoted | `win` +0.85 |

All $1, all placed without touching the page. The last three passed no payout.

> These captures predate the 0.86 account floor. `execution.min_payout` is now
> 86, so a demo order is refused unless the live quote reaches it; the 85 rows
> above are protocol evidence, not the current gate.

From the journal of the corrected order: send → confirmed in **0.364 s**; the
whole sequence including the refusal and correction in **0.934 s**.

---

## Known gaps

- Only the demo balance has exercised the order path in this document; the live
  lane is an owner-authorized trial recorded in `run.json`, not validated protocol.
- The 30-second floor is measured on BCHUSD-OTC; another asset may differ. Confirm
  with `tools trade quote --asset <symbol>` before adding a lane.
- Multi-tab routing is verified by unit test and by `run.json` attribution, but the
  broker has not been observed rejecting a duplicate `request_id`; treat a broadcast
  order frame as an incident, not a no-op.
- Automated order placement likely violates the broker's terms; the demo account
  is the boundary.

---

## Related Documentation

- [Package reference](../../iqoption_api/README.md) — modules, protocol shapes, inspector
- [Broker History](../data/10_BROKER_HISTORY.md)
- [Execution and Resolution](14_EXECUTION_AND_RESOLUTION.md)
- [Tools](../../tools/README.md)

---

*Last updated: 2026-12-13*
