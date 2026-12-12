# Interfaces

Status: Current

> The contracts that cross a boundary: the browser-to-receiver envelope, the normalized tick, the vendored engine surface, the execution protocol, and the planned broker API.

---

## 1. Browser → Receiver

`content.js` opens `ws://localhost:8765` and sends **the raw broker frame as a JSON string**. There is no wrapper envelope today.

The receiver accepts a frame only when all of these hold:

| Check | Rule |
|---|---|
| JSON | parses to an object |
| Type | `name == "candle-generated"` |
| Payload | `msg` is an object |
| Identity | `msg.active_id` is present |

On acceptance it copies `msg`, adds `received_at` (local ISO timestamp with offset), appends to a bounded per-`active_id` buffer (`HISTORY_LIMIT = 500`), and calls the installed tick sink with `(active_id, tick_data)`.

Any other frame type is ignored. Widening this allowlist is part of the planned API work and must not change the paper lane's behaviour.

---

## 2. Receiver → TickData

`engines/market/ticks.py::normalize_tick` resolves the asset and rejects a frame with a reason code:

| Reason | Cause |
|---|---|
| `asset_mismatch` | the id resolves to a different symbol in the registry |
| `asset_unresolved` | the id is unknown and no `asset.active_id` override is set |
| `other_active_id` | the id is unknown and does not match the override |
| `invalid_price` | `close` is missing, non-numeric, non-finite, or `<= 0` |
| `missing_received_at` / `invalid_received_at` | the local stamp is absent or unparsable |

The registry wins over a stale `asset.active_id`, so a wrong pin cannot silently attribute another instrument's ticks.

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

The broker `at` field is preserved in the raw record but never used as the event time.

---

## 3. Feed

`ReceiverFeed` installs the sink, enqueues a bounded copy, and emits normalized ticks. Rejected frames increment a counter and return `None`; they do not raise. A full queue drops the oldest entry and counts a drop.

---

## 4. Vendored Engine Surface

`engines/signal/runtime.py` uses:

| Call | Purpose |
|---|---|
| `DataEngine(asset, event_min_tick_size=...)` | Build context from ticks |
| `DataEngine.on_tick(...)` | Produce a market snapshot |
| `CandidateLedger.on_tick(...)` | Record candidate context |
| `TriggerEngine.update_from_context(...)` | Feed the trigger |
| `TriggerEngine.generate_signal(...)` | Produce a signal or nothing |

The runtime calls the trigger directly. It does not add the donor's `ModelRunner`, arbiter, or a second signal path.

---

## 5. Execution Protocol

```python
class ExecutionEngine(Protocol):
    @property
    def active_trade(self) -> Optional[PaperTrade]: ...
    def on_tick(self, tick_time: float, price: float) -> Optional[Settlement]: ...
    def on_signal(self, signal: Signal, tick_time: float, price: float) -> Optional[PaperTrade]: ...
    def close(self, tick_time: Optional[float] = None) -> Optional[Settlement]: ...
```

Paper implementation: one open trade, fixed stake, expiry at `entry + duration`, settlement at the first valid tick at/after expiry, draw on equal prices.

A broker adapter will settle from broker events and add a settlement channel; `on_tick` will not be the source of truth.

---

## 6. Planned: Broker API Transport

```python
class Transport(Protocol):
    async def send(self, frame: dict) -> None: ...
    async def request(self, name: str, body: dict, *, timeout: float) -> dict: ...
    async def frames(self) -> AsyncIterator[dict]: ...
```

Implementations: `extension` (default), `direct` (`websockets` + `ssid`), `cdp` (fallback). See [IQ Option API](19_IQ_OPTION_API.md).

---

## 7. Representation Rules

1. Times crossing a boundary are epoch milliseconds, except `received_at`, which is an ISO string at the receiver edge.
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

*Last updated: 2026-12-12*
