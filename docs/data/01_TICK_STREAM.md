# Tick Stream Contract

Status: Current

> This document defines what the project means by a **tick event**, what the bridge accepts, how a subscription consumes it, and what must be validated before the stream is used for candles, AMT features, or models.

---

## Definition

In this project, a **tick event** is one live price update forwarded by the Chrome extension, accepted by `iqoption_api/ticks.py`, and delivered to a subscription.

A tick event is **not** an exchange trade print. It is a broker-originated price update observed through the browser's WebSocket connection. The payload does not contain true traded volume or Level 2 depth.

The IQ Option message envelope uses the name `candle-generated`. That name is an implementation detail of the feed and must not be confused with the project's own 1-minute candle layer. The project's candles are built later from tick events.

---

## Current Envelope

The extension wraps every broker frame in a capture envelope and forwards the original JSON string as `payload`:

```json
{
  "source": "IQ_CAPTURE",
  "direction": "in",
  "t": 1797103874123,
  "payload": "{\"name\":\"candle-generated\",\"msg\":{...}}"
}
```

`iqoption_api/transport.py` unwraps the envelope. `iqoption_api/ticks.py` then requires:

```json
{
  "name": "candle-generated",
  "msg": {
    "active_id": 2148,
    "size": 60,
    "at": 1797103874000000000,
    "open": 161.962955,
    "close": 162.047955,
    "min": 161.836395,
    "max": 162.083155,
    "volume": 0
  }
}
```

### Outer Fields

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `name` | string | Yes | Must equal `"candle-generated"` |
| `msg` | object | Yes | Payload must be a JSON object |

Only **inbound** frames (`direction == "in"`) are ticks. Outbound frames are the page's own requests and are ignored.

### Payload Fields

| Field | Type | Required | Trusted? | Notes |
|-------|------|----------|----------|-------|
| `active_id` | string or number | Yes | Yes | Primary instrument key |
| `close` | number | Yes | Treat as price | The current price of the update |
| `open` | number | No | Treat as price | Opening price of the update window |
| `min` | number | No | Treat as price | Low of the update window |
| `max` | number | No | Treat as price | High of the update window |
| `volume` | number | No | **No** | Always `0`; not traded volume |
| `at` | number | No | **Staleness only** | Nanoseconds since the epoch; never promoted to an event timestamp |
| `size` | number | No | Yes | Feed bar width in seconds, if present |
| `id` | number | No | Yes | Broker bar id, if present |
| `symbol` / `ticker` / `asset` / `asset_name` / `active_name` / `instrument` / `instrument_name` / `underlying` / `name` | string | No | Informational | Used for log labels only |

`IDENTITY_FIELDS` in `iqoption_api/ticks.py` lists the identity fields used for log labels. They are not the asset identity; the registry is.

---

## Subscription Behaviour

`iqoption_api/ticks.py` performs these steps for every inbound frame:

1. Unwrap the envelope and parse the payload as JSON. A malformed payload is counted as `malformed` and ignored.
2. Require `name == "candle-generated"`.
3. Require `msg` to be an object with `active_id` and a finite, positive `close`.
4. Convert `msg.at` (nanoseconds) to seconds as `broker_at`.
5. Drop the tick as `stale` when `now - broker_at > 5` seconds (`STALE_AFTER_SECONDS`), because the extension replays its queue on reconnect.
6. Drop duplicate deliveries of the same broker frame per `active_id`, keyed by the raw broker `at` timestamp (10 s window); a frame without `at` falls back to its full message content (1 s window). This removes repeated frames when two open tabs stream the same asset while preserving distinct updates at the same price. Each dropped frame is counted as `duplicate`.
7. Stamp `received_at` from the local clock.
8. Fan the tick out to every subscription whose `active_id` matches, or that subscribed to all assets.

### Subscription Semantics

A subscription is a **filter and a queue over one shared stream**. It is not a request the broker answers: subscribing to an asset does not make the page stream it. If that asset's chart is closed, nothing arrives.

```python
client = IQClient(assets=registry)
await client.connect()
subscription = client.subscribe("BCHUSD_otc")   # or an active_id
async for tick in subscription:
    ...                                          # tick.received_at, tick.price, tick.payload
```

| Property | Meaning |
|---|---|
| Depth | `DEFAULT_QUEUE` (4096) ticks per subscription |
| Overflow | The oldest tick is dropped and counted as `dropped` |
| History | Optional `history=n` keeps the last `n` events in memory |
| Close | `close()` ends the iterator; `stop()` on the feed closes every subscription |
| Counters | `dropped`, `queued` per subscription; `received`, `stale`, `malformed`, `duplicate`, `delivered`, `dropped` on the feed |

Many subscriptions may run at once. The account lanes each use their own asset subscription; `runner.py asset-discover <account>` uses the wildcard subscription (`subscribe_all()`) to report every `active_id` the page is pushing.

---

## Timestamp Semantics

The project uses **one timestamp**: the local receipt time.

| Time | Source | Status |
|------|--------|--------|
| Receipt time | Local clock, captured when the frame is accepted (`TickEvent.received_at`, epoch seconds) | Implemented |
| Payload `at` | `msg.at` | Kept as `broker_at`; used only to reject replayed frames |

`msg.at` is not used for ordering, bucketing, or labels.

### Decided Timestamp Rules

- Record `received_at` for every accepted frame.
- Bucket candles by absolute minute, which matches the local minute for every real UTC offset and keeps repeated local minutes distinct across a daylight-saving change.
- Order ticks by `received_at`.
- Use one instrument at a time in the paper lane. The API supports several subscriptions, but the page only streams what it is displaying.

The staleness guard assumes the local clock and the broker clock are roughly aligned. A large skew shows up as a rising `stale` counter rather than as silently wrong data.

---

## Data Quality Rules

### Implemented Today

- The envelope must be valid JSON with a string `payload`.
- The payload must be a JSON object.
- Outer `name` must equal `"candle-generated"`.
- `msg` must be an object carrying `active_id` and a finite, positive `close`.
- Only inbound frames are ticks.
- Every accepted tick is stamped with `received_at`.
- Duplicate prices and distinct repeated updates are preserved; each delivered tick gets a stream `sequence`.
- Duplicate delivery of the same broker frame (same `active_id` and broker `at`, for example from two open tabs streaming the same asset) is dropped and counted as `duplicate`; a frame without `at` uses full message identity over a short window.
- A frame older than `STALE_AFTER_SECONDS` is rejected as `stale`.

### Not Implemented

| Rule | Purpose |
|------|---------|
| Detect gaps and reconnects | Mark periods with missing data explicitly |
| Track message rate per `active_id` | Detect stale or stalled instruments |
| Flag unknown/renamed message types | Detect feed schema drift |
| Count dropped extension-queue messages | Make data loss visible |

### Invalid-Frame Policy

Invalid frames are counted, not silently discarded. The feed exposes `received`, `stale`, `malformed`, `delivered`, and `dropped`, and the paper run record carries them in `feed`.

---

## Persistence

The bridge and the subscription do not persist. They validate, stamp, buffer, and deliver.

Persistence belongs to the consumer:

- `runner.py <account>` journals ticks, signals, and trades per run under `data/runs/{run_id}/`; `--paper` and `--signal-only` select local/no-order execution.
- `tools history_data harvest` writes broker candles under `data/history/assets/{asset}/`.

The payload `at` value is retained inside `TickEvent.payload` and never becomes a timestamp column. Run-journal schemas are documented in [Paper Runtime and Engines](../system/18_PAPER_RUNTIME_AND_ENGINES.md).

Run journals are session-scoped, not training data. See [Dataset Store](11_DATASET_STORE.md).

### Duplicate Policy

The bridge may receive the same broker update more than once when several IQ Option tabs are open on the same account and profile (for example one tab holding an asset while another tab still streams it). Tick ingress suppresses these duplicate deliveries per `active_id` by broker frame identity (raw `msg.at`, or the full message when `at` is absent) before a `TickEvent` or `sequence` is assigned. Rejected duplicates increment the feed's `duplicate` counter and are logged once per asset.

Distinct broker updates are never merged, even when their price is unchanged: a new `msg.at` is a new tick with its own `sequence`. A true gap or reconnect is not filled or replayed; stale frames still drop via the staleness guard. Multi-tab overlap is therefore safe for tick consumers, while the bridge logs a warning naming the clients streaming the same `active_id`.

---

## Open Questions

- Does the page stream `candle-generated` for assets other than the one on the visible chart?
- Does the feed send repeated identical frames, and what do those repeats mean for tick density? (Answered: multiple open tabs can forward the same broker frame; `TickFeed` dedupes by broker `at` per asset.)
- Are there other message types that carry price updates and should be captured?
- What is the expected message rate per `active_id` during an active session?

---

## Related Documentation

- [System overview](../system/01_OVERVIEW.md)
- [Interfaces](../system/04_INTERFACES.md)
- [1-minute candle aggregation](03_CANDLE_AGGREGATION.md)
- [Asset identities](02_ASSET_IDENTITIES.md)
- [IQ Option API](../system/19_IQ_OPTION_API.md)
- [Limitations and improvement backlog](../system/10_LIMITATIONS_AND_BACKLOG.md)
- [Data pipeline](../system/07_DATA_PIPELINE.md)

---

*Last updated: 2026-12-14*
