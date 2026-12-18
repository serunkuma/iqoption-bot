# `iqoption_api`

Status: Current

Places Blitz orders on IQ Option by driving the Chrome extension's existing
WebSocket. Every frame shape below was captured from a real session; nothing
here is invented.

```python
from iqoption_api import IQClient, OrderLimits

client = IQClient(
    journal_path="data/trade/orders.jsonl",
    limits=OrderLimits(max_stake=1.0, demo_only=True),
)
async with client:
    await client.sync_time()
    balance = await client.balance(demo=True)
    order = await client.buy(
        active_id=2148, direction="call", stake=1.0,
        expiration_size=60, payout=85,
    )
    settlement = await client.wait_settlement(order.option_id)
```

---

## Modules

| Module | Responsibility |
|---|---|
| `transport.py` | Local bridge on `ws://127.0.0.1:<bridge.port>` (default `8766`): receive frames from every tab in that Chrome profile, send a frame to **one** client, fan out to sinks, wait for a predicate |
| `ticks.py` | Per-asset tick subscriptions over that one stream: `received_at`, staleness guard, bounded queues |
| `protocol.py` | Frame builders and parsers, one per captured shape |
| `session.py` | Balance discovery and demo/real selection |
| `orders.py` | Hard limits checked immediately before a send |
| `journal.py` | Append-only JSONL order log, fsynced before the frame leaves |
| `client.py` | `IQClient` facade |
| `models.py` | `Balance`, `Order`, `Position`, `Settlement` |
| `errors.py` | Typed failures |
| `inspect.py` | Read a frame log and pair orders with replies and settlements |

`tools/history_data` imports `transport.py` too, so capture and trading share one
socket and cannot fight over the port.

---

## Command routing

Each open IQ tab runs its own `content.js` and therefore its own WebSocket to the
bridge. The bridge gives every connection a client id and tracks every client that
streamed each `active_id` (the most recent connected streamer is the owner), because a
tab only pushes `candle-generated` for the charts it has open. Multiple tabs can
stream the same asset; the bridge logs a warning naming the clients and tick ingress
deduplicates the repeated frames.

```python
await bridge.send_frame(frame, active_id=1912)   # an owner tab for gold
await bridge.send_frame(frame)                   # one arbitrary client
await bridge.send_all(message)                   # explicit broadcast (history tool)
```

An order must be addressed: broadcasting `open-option` would inject the same frame
into every open chart, and each page would send it to the broker on its own socket.
Verified against a real server with two connected clients - the addressed tab receives
the frame and the other receives nothing. If one streaming tab disconnects, ownership
falls back to another connected tab that streamed the same asset.

---

## Tick subscriptions

The bridge sees every frame, so a subscription is a filter and a queue over one
shared stream — not a request the broker answers. If the chart for an asset is
closed, nothing arrives for it.

```python
from iqoption_api import IQClient

client = IQClient(assets=registry)      # registry: anything with id_for(name)
await client.connect()                  # waits for the extension, drains replay
subscription = client.subscribe("BCHUSD_otc")   # or an active_id
event = await subscription.next(timeout=2.0)
event.active_id, event.price, event.received_at, event.broker_at, event.sequence
```

| Rule | Value |
|---|---|
| Accepted frame | inbound, `name == "candle-generated"`, finite positive `close` |
| Event timestamp | `received_at`, local epoch seconds |
| Broker `at` | kept as `broker_at`; used to reject replays and identify duplicate deliveries |
| Staleness | frames older than `STALE_AFTER_SECONDS = 5` are dropped and counted |
| Duplicates | same `active_id` + broker `at` within 10 s (message hash within 1 s without `at`) dropped and counted as `duplicate`; distinct same-price updates are preserved |
| Queue | `DEFAULT_QUEUE = 4096`; overflow drops the oldest tick |
| Many readers | any number of subscriptions per feed, plus `subscribe_all()` |
| Counters | `received`, `stale`, `malformed`, `duplicate`, `delivered`, `dropped` |

`candles-generated` is deliberately **not** accepted as a tick: widening the
allowlist would change what the paper lane consumes and needs its own decision.

---

## Protocol, as observed

### Placing an order

```json
{"name":"sendMessage","request_id":"900002","local_time":819556,
 "msg":{"name":"binary-options.open-option","version":"2.0",
        "body":{"user_balance_id":108121381,"active_id":2148,"option_type_id":12,
                "direction":"call","expired":1797170799,"refund_value":0,
                "price":1,"value":186361885,"profit_percent":85,
                "expiration_size":60}}}
```

| Field | Rule | Evidence |
|---|---|---|
| `option_type_id` | `12` — Blitz | captured order |
| `price` | stake | captured order |
| `value` | reference price × 1 000 000 | `186.361885 → 186361885` |
| `expired` | `server_now + expiration_size − 1` | advisory; see below |
| `expiration_size` | seconds; **minimum 30**, 45 and 60 also verified | `exp − created` |
| `profit_percent` | payout percent — **mandatory** | broker rejects without it |
| `user_balance_id` | demo balance id | `balances` reply, `type: 4` |

**The broker decides the expiry.** Two live orders sent `expired` values that
would have produced 19-second contracts and were still opened for 60 seconds:
the reply always had `exp − created = expiration_size`.

**The expiry floor is 30 seconds.** Sizes 1, 5, 15, 20, 25 and 29 were all
refused with the same message, and 30, 45 and 60 were accepted:

```text
Cannot purchase an option (active is suspended)
```

That message is misleading — the asset is trading fine; the expiry is simply
below the floor. `--expired-in` was used to rule out the `expired` field: a
1-second size with a 30-second `expired` offset was refused identically.

### Payout is quoted, not guessed

`profit_percent` cannot be omitted — the broker answers:

```text
mandatory field OpenOptionRequestV2.ProfitPercent is not found in the json
```

The page gets the number from its own request:

```json
{"name":"sendMessage","request_id":"…",
 "msg":{"name":"trading-settings.get-trading-group-params","version":"2.0",
        "body":{"instrument_type":"blitz-option"}}}
```

The reply is a table, and `value` is a **commission**, not a payout:

```json
{"name":"trading-params",
 "msg":{"commissions":[{"active_id":1897,"value":17},
                       {"active_id":2148,"value":15}]}}
```

```text
payout = 100 − commission        # 15 → 85
```

`IQClient.payout()` performs exactly that request and conversion, and `buy()`
calls it when no payout is supplied, so `--payout` is optional.

A wrong rate is answered with the real one, which makes the client
self-correcting:

```json
{"name":"option","msg":{
  "message":"The option has not been purchased because of the profit rate change.",
  "result":{"actual_commission":{"active_id":2148,"commission":15}}}}
```

The order never opened, so one correction is safe: the client resends at
`100 − actual_commission` and journals both attempts. A **timeout** is still a
hard stop — it never resends.

### Confirmation

| Frame | Meaning |
|---|---|
| `result {success:true}` | acknowledged only — never sufficient |
| `option` (same `request_id`) | authoritative: `id`, `value` (fill), `exp`, `profit_income` |
| `option` with `msg.message` | **rejection** — no `id`, so check it first |
| `position-changed` `result:"opened"` | position opened |
| `position-changed` `result:"win"` / `"loose"` | settlement and profit |
| `positions-state` | live PnL; delayed, not used for confirmation |

The broker spells a loss `loose`. `profit_income: 185` means a payout of 85.

### Account state

Asked for, never awaited — an idle page pushes nothing.

| Request | Reply |
|---|---|
| `internal-billing.get-balances` v1.0, `types_ids: [1,4,2]` | `balances` list |
| `portfolio.get-positions` v4.0 | `positions` list |
| `portfolio.get-history-positions` v2.0 (`user_id`, `user_balance_id`, `instrument_types: ["blitz-option"]`, `start`, `end`) | `history-positions` (`positions` list) |

### Settlement reconciliation from closed history

A pushed `position-changed` frame can be lost during a short page-socket or
network gap, especially when expiry falls inside the gap. The closed-history
reply carries the same broker option identity and terminal result so the engine
can recover without inventing an outcome:

```json
{"name":"history-positions",
 "msg":{"positions":[{"external_id":14552024209,
   "instrument_type":"blitz-option","status":"closed",
   "close_reason":"win","close_profit":5.55,"invest":3,
   "close_quote":289.104955,
   "raw_event":{"binary_options_option_changed1":{
     "option_id":14552024209,"result":"win","amount":3,
     "profit_amount":5.55,"expiration_value":289.104955}}}],
   "limit":300}}
```

`protocol.parse_history_settlement()` matches by option id and accepts only a
`status: "closed"` row with a recognised terminal result. `IQClient.reconcile_settlement()`
queries the trade's `created` window with `instrument_types: ["blitz-option"]`
and journals a `settlement` row with `source: "broker_reconcile"`. Shape fixture:
`tests/fixtures/history_positions_blitz.json`
(`sha256: a2fff7a245db6d093f80e7e3ac1eeb6ca77429d5fa0b172a1b94304de0611d91`,
identifiers sanitized).

### Prices

| Frame | Field | Notes |
|---|---|---|
| `candle-generated` | `close` | one bar update |
| `candles-generated` | `value` | tick stream, several per second |

The client takes the newest of either and refuses a price older than 5 seconds.
The broker fills at its own price, so the reply's `value` is what matters.

---

## Safety

| Guard | Behaviour |
|---|---|
| Demo only | refuses unless the balance type is 4 |
| One open position | asks `portfolio.get-positions` before sending |
| Stake cap | `max_stake`, default 1.0 |
| Session cap | `max_trades_per_session` |
| Journal | intent written and fsynced before the frame leaves |
| No retry | a timeout halts; a buy is never resent |
| Stale price | a reference older than 5 s is refused |
| Kill switch | `data/trade/KILL` blocks every send |
| Payout floor | `buy(min_payout=…)` refuses a quoted or corrected rate below it before sending |
| Lost reply | asks for open positions before failing, and names any it finds |
| Lost settlement push | reconciles closed Blitz history by option id before timing out; failure still halts |

A confirmed `Order` carries `request_id`, `option_id`, `created`, `expiry`,
`open_price`, and `payout_percent`. A `Position` carries `option_id` when the
reply exposes `external_id` or the nested raw event, which lets the bot adopt a
position left open by an earlier run.

---

## Inspecting a log

`inspect.py` reads either log shape — `data/capture/<session>/frames.jsonl` from
the history tool, or `data/trade/frames-<stamp>.jsonl` from
`trade buy --log-frames` — and pairs each order with its reply and settlement.

```python
from iqoption_api import inspect

report = inspect.build_report("data/trade/frames-20261213T170653.jsonl")
for order in report.orders:
    print(order.describe(), order.outcome)
```

| Helper | Returns |
|---|---|
| `read_frames(path)` | normalised `Frame` objects |
| `order_requests(frames)` | outgoing order frames |
| `replies(frames, request_id)` | frames answering that id |
| `settlements(frames)` | position events that opened, won, or lost |
| `payout_candidates(frames)` | frames carrying a payout or quote key |
| `grep(frames, text)` | frames containing text |
| `latest_log(root)` | newest log under a data root |
| `build_report(path)` | orders paired with replies and settlements |

This is how every claim above was found. The payout was located the same way:
`trade inspect --payout` on a live log surfaces the frames carrying a payout or
commission key, and the request that produces them is
`trading-settings.get-trading-group-params`.

---

## Verified on demo

| Order | Direction | Size | Payout | Outcome |
|---|---|---|---|---|
| `14538502354` | call | 60 s | 85 | `loose` |
| `14538504929` | put | 60 s | 85 | `loose` |
| `14538556254` | call | 30 s | 85 | opened |
| `14538559212` | call | 45 s | 85 | opened |
| `14538570221` | call | 30 s | 85 quoted | **`win`** +0.85 |
| `14538573843` | put | 30 s | 70 → 85 corrected | **`win`** +0.85 |
| `14538580199` | call | 30 s | 85 quoted | **`win`** +0.85 |

$1 each. The last three used no payout argument at all.

### Timing

From the journal of the corrected order: send → confirmed in **0.364 s**, and
the whole sequence (refused at 70, corrected, confirmed) in **0.934 s**.

---

## Known gaps

- Only the demo balance has been exercised.
- The 30-second floor is measured on BCHUSD-OTC; another asset may differ.
- No real-money path, and none should be added without the validation gate.
- Automated order placement likely violates the broker's terms; the demo account
  is the boundary.

---

*Last updated: 2026-12-13*
