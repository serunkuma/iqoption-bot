# IQ Option API

Status: Historical

> **Removed 2026-12-13.** The `iqoption_api/` package was deleted: history is collected by scrolling the chart (`tools history_data harvest`), which needs no send path. Kept as a record for a future broker order path. See [Broker History](../data/10_BROKER_HISTORY.md) and [Active Build Plan](../planning/active-build-plan.md).

> The private, in-repo `iqoption_api/` package: broker history fetching and Blitz trade execution.

---

## Why It Exists

The bot needs two things from the broker that tick ingress does not provide:

1. **History** — candles and ticks from before the receiver was running.
2. **Execution** — placing a Blitz order and learning its outcome.

Both speak the same WebSocket protocol as the page, so both belong in one package with one transport. The bot keeps risk, selection, and storage; the API only speaks broker.

---

## Package Layout

```text
iqoption_api/
├── __init__.py          public surface: IQClient, Candle, Tick, Asset, Quote, Order, Position, errors
├── client.py            IQClient facade
├── session.py           ssid, balances, demo vs real balance id
├── transport/
│   ├── base.py          Transport protocol: send / request / frames
│   ├── extension.py     via the receiver bridge (default)
│   ├── direct.py        standalone websockets + ssid
│   └── cdp.py           Runtime.evaluate fallback
├── protocol/
│   ├── frames.py        encode/decode, name allowlist
│   ├── correlate.py     request/response matching and timeouts
│   └── PROTOCOL_VERSION
├── market/
│   ├── assets.py        active_id ↔ name, option family, durations
│   ├── quotes.py        payout, availability, round boundary
│   └── history.py       candles + ticks pagination, cache, rate limit
├── trade/
│   ├── orders.py        buy, order state machine, caps
│   ├── positions.py     open/closed from broker events
│   └── journal.py       append-only order log, fsync before send
├── models.py            wire-level dataclasses
└── errors.py            typed taxonomy
```

### Dependency rules

- `iqoption_api/` must not import `pocket_core` or `engines`.
- `selenium` is never imported at module scope; it is only needed by the CDP transport.
- `websockets` (already pinned) is the only hard dependency.

---

## Transport

```python
class Transport(Protocol):
    async def send(self, frame: dict) -> None: ...
    async def request(self, name: str, body: dict, *, timeout: float) -> dict: ...
    async def frames(self) -> AsyncIterator[dict]: ...
```

| Implementation | Use | Cost |
|---|---|---|
| `extension` | default for everything | Chrome and the extension must be open |
| `direct` | bulk history, headless backfill | needs an `ssid`; may evict the browser session |
| `cdp` | fallback if the extension is disabled | needs `--remote-debugging-port` |

**Correlation is the hard part.** The broker does not reliably echo request ids, so responses are matched on `(name, active_id)` against a per-key FIFO of pending requests, with a monotonic generation counter so a timeout can never resolve a later request. A naive client silently returns the wrong candle window here.

The `direct` transport carries an unresolved risk: the broker may allow only one authenticated session per `ssid`, so opening a second socket could evict the browser. This is settled empirically by the history probe, not assumed.

---

## Two Different Error Philosophies

|  | History | Execution |
|---|---|---|
| Guarantee | at-least-once | **at-most-once** |
| Retry | yes, backoff + dedupe | **never** |
| Duplicate cost | overlapping windows | a second real position |
| Truth source | broker response | broker position events |

The transport never retries on its own. `request(..., idempotent=False)` for any `buy*` frame; the policy lives in the caller.

---

## History

```python
candles = await api.history.candles(asset.id, size=60, count=500)
ticks   = await api.history.ticks(asset.id, count=2000)
```

- Paginate on the broker's `to` + `count`, walking backwards until `count` is reached or a floor is hit.
- Drop the forming bar; it differs between calls.
- Dedupe by bar start.
- Cache to Parquet keyed by `(asset, size, day)`; re-request only the tail.
- Token-bucket rate limit per connection.
- Everything returned is `provenance="broker_seed"`, never `live`.

The exact frame names, versions, units, and limits are **not assumed**. They are discovered by the probe and pinned as fixtures. See [Broker History](../data/10_BROKER_HISTORY.md).

---

## Execution (Blitz)

```python
order = await api.trade.buy(asset.id, amount=1.0, direction="call", demo=True)
position = await api.trade.wait_position(order.id, timeout=5.0)
```

`buy()` takes **no duration**: a Blitz round expires on the wall-clock minute boundary, so the expiry comes from the live quote, not from the caller.

### Two-phase flow

1. Append the intent to `trade/journal.py` and **fsync**. Abort if this fails.
2. Subscribe to position events **first**, so a fast fill cannot be missed.
3. Send exactly once. No retry.
4. Confirm by returned id or by a matching position event.
5. Unresolved after timeout → **halt** the lane and reconcile from open positions.

### Caps live in the library

`max_amount`, `max_open`, trades per session, and daily loss are enforced in `trade/orders.py`, with the bot configuring stricter values. A strategy bug must not become a money bug.

### Settlement

Settlement comes from broker close events. A local tick comparison is recorded as a **shadow estimate** for parity only; it is never the source of truth.

---

## Session and Balance

Demo and real accounts have different balance ids. `session.py` reads balances and `buy(demo=True)` resolves the demo id; it is never hard-coded. `ssid` is never logged, never written to `settings.json`, and never committed.

---

## Error Taxonomy

| Error | Meaning | Caller action |
|---|---|---|
| `NotAuthenticated` | `ssid` rejected or expired | re-extract from the browser |
| `TransportClosed` | socket went away | reconnect, then reconcile |
| `AssetClosed` | market not open | skip; no retry |
| `RoundClosed` | the Blitz round already expired | skip; no retry |
| `InsufficientBalance` | balance below stake | halt |
| `PriceChanged` | quote moved out of tolerance | treat as no-trade |
| `Rejected` | broker declined, with a reason string | journal and halt |
| `Timeout` | no response in time | **halt** for a buy; retry for history |

---

## Milestones

| # | Deliverable | Acceptance |
|---|---|---|
| A1 | Skeleton: models, errors, `Transport`, `FakeTransport` | unit tests, zero network |
| A2 | Extension send path | a sent frame appears in broker traffic; paper lane unchanged |
| A3 | History probe | verdict table + fixtures |
| A4 | History client | `runner.py history` writes Parquet; rerun is a no-op |
| A5 | Assets and quotes | `asset_names.json` populated |
| A6 | Blitz demo buy | ≥20 demo orders, zero duplicates, zero unjournaled sends |
| A7 | Live adapter | paper-vs-broker parity report |

---

## Out of Scope

- Strategy, signal selection, and risk sizing (the bot owns those).
- Multi-asset rotation.
- Real-money order placement before the validation gate.
- Training models (IQ owns training, but not here).

---

## Related Documentation

- [Active Build Plan](../planning/active-build-plan.md)
- [Broker History](../data/10_BROKER_HISTORY.md)
- [Dataset Store](../data/11_DATASET_STORE.md)
- [Execution and Resolution](14_EXECUTION_AND_RESOLUTION.md)
- [Interfaces](04_INTERFACES.md)

---

*Last updated: 2026-12-12*
