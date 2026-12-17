# Interfaces

Status: Current

> The contracts that cross a boundary: the browser-to-bridge envelope, the tick subscription, the normalized tick, the engine surface, the execution protocol, and the broker API.

---

## 1. Browser → Bridge

`content.js` opens the Chrome profile's explicitly configured bridge URL (`ws://127.0.0.1:<port>`; extension v1.10 top popup **Bridge port** card; no auto-connect until set) and forwards **every** broker frame in both directions inside a capture envelope:

```json
{ "source": "IQ_CAPTURE", "direction": "in", "t": 1797103874123, "payload": "<raw broker frame>" }
```

`iqoption_api/transport.py::ExtensionBridge` unwraps it, remembers the last 20,000 frames, and calls every attached sink. Every open IQ tab runs its own `content.js`, so the bridge receives **one interleaved stream from every chart that is open**; each client is assigned an id, and the bridge records which client last streamed each `active_id`. `iqoption_api/ticks.py` accepts a frame as a tick only when all of these hold:

| Check | Rule |
|---|---|
| Direction | `direction == "in"` |
| JSON | `payload` parses to an object |
| Type | `name == "candle-generated"` |
| Payload | `msg` is an object |
| Identity | `msg.active_id` is present |
| Price | `msg.close` is finite and `> 0` |
| Freshness | `now - msg.at/1e9 <= 5` seconds |

On acceptance it stamps `received_at` from the local clock and delivers a `TickEvent` to every matching subscription. Any other frame type is ignored. Widening this allowlist must not change the paper lane's behaviour.

---

## 2. Subscription → TickData

`engines/market/ticks.py::normalize_tick` resolves the asset and rejects a frame with a reason code:

| Reason | Cause |
|---|---|
| `asset_mismatch` | the id resolves to a different symbol in the registry |
| `asset_unresolved` | the id is unknown and no `asset.active_id` override is set |
| `other_active_id` | the id is unknown and does not match the override |
| `invalid_price` | `close` is missing, non-numeric, non-finite, or `<= 0` |
| `missing_received_at` / `invalid_received_at` | the local stamp is absent or unparsable |

The registry wins over a stale `asset.active_id`, so a wrong pin cannot silently attribute another instrument's ticks. Because the subscription already filters by `active_id`, these rejections are a second guard rather than the primary filter.

Accepted ticks become:

```python
TickData(
    current_price=close,
    previous_price=previous,
    timestamp_ms=received_at * 1000,
    asset=registry.name_for(active_id) or symbol,
    bid=price, ask=price,
    sequence=monotonic,
)
```

The broker `at` field is kept as `TickEvent.broker_at` for staleness and never used as the event time.

---

## 3. Feed

`engines/market/feed.py::BridgeFeed` subscribes to the configured symbol, normalizes each event, and emits ticks. Rejections increment a counter and are skipped; they do not reach the runtime. A closed subscription raises `FeedClosed`.

One feed exists per lane, so five lanes hold five subscriptions over the same
bridge stream. A subscription is a filter and a queue, not a broker request: a lane
whose chart is closed simply receives nothing.

---

## 4. Engine Surface

`engines/signal/runtime.py` uses:

| Call | Purpose |
|---|---|
| `DataEngine(asset, event_min_tick_size=...)` | Build context from ticks |
| `DataEngine.on_tick(...)` | Produce a market snapshot |
| `CandidateLedger.on_tick(...)` | Record candidate context |
| `TriggerEngine.update_from_context(...)` | Feed the trigger |
| `TriggerEngine.generate_signal(...)` | Produce a signal or nothing |

The runtime calls the trigger directly. It does not add the donor's `ModelRunner`, arbiter, or a second signal path. See [Donor Absorption Record](../reference/DONOR_ABSORPTION.md).

---

## 5. Execution Protocol

```python
class ExecutionEngine(Protocol):
    @property
    def active_trade(self) -> Optional[TradeRecord]: ...
    async def start(self) -> None: ...
    async def on_tick(self, tick_time: float, price: float) -> Optional[Settlement]: ...
    async def on_signal(self, signal: Signal, tick_time: float, price: float) -> Optional[TradeRecord]: ...
    async def close(self, tick_time: Optional[float] = None) -> Optional[Settlement]: ...
```

`PaperExecutionEngine` settles from local ticks. `BlitzExecutionEngine` places
one demo order through `IQClient`, confirms from the `option` frame, and settles
from the broker's `position-changed`; `on_tick` only drains the completed
settlement. Both are selected by the account kind/runtime modifier and write the same
`TradeRecord` row.

Each lane owns one engine. `engines/execution/portfolio.py::Portfolio` is shared by
all of them and owns the single `ExecutionGuard`, the per-asset and account-wide
exposure counts, and the live day ledger; a guard halt stops every lane.

---

## 6. Broker API Transport

```python
class Transport(Protocol):
    async def send(self, frame: dict) -> None: ...
    async def request(self, name: str, body: dict, *, timeout: float) -> dict: ...
    async def frames(self) -> AsyncIterator[dict]: ...
```

The implemented transport is the extension bridge. `iqoption_api/transport.py` also exposes `add_sink`, `send_frame`, `send_one`, `send_all`, `client_for`, `wait_for`, `last_price`, and `cursor`. See [IQ Option API](19_IQ_OPTION_API.md).

`send_frame` targets **exactly one** client: the one whose chart streams the frame's `active_id`, else a named client, else one arbitrary client. `send_all` is an explicit broadcast reserved for the history tool, which must page whichever chart is open. An `open-option` frame must never be broadcast: every open tab would inject the same frame into its own broker socket.

---

## 7. Representation Rules

1. Times crossing a boundary are epoch milliseconds, except `received_at`, which is epoch seconds at the subscription edge and `timestamp_ms` once normalized.
2. Prices are floats; never strings.
3. Direction is `CALL` / `PUT` in data, `call` / `put` in protocol.
4. Provenance crosses every dataset boundary as `live` or `broker_seed`.
5. No component mutates another component's dataclass in place.

---

## Related Documentation

- [Components](02_COMPONENTS.md)
- [Tick Stream Contract](../data/01_TICK_STREAM.md)
- [Execution and Resolution](14_EXECUTION_AND_RESOLUTION.md)
- [IQ Option API](19_IQ_OPTION_API.md)

---

*Last updated: 2026-12-14*
