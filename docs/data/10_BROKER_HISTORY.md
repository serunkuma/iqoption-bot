# Broker History

Status: Planning

> How IQ Option broker history is fetched, verified, and stored. **Nothing here is a confirmed protocol fact yet** — the frame shapes are discovered by the probe and pinned as fixtures before any client code depends on them.

---

## What History Is For

| Use | Allowed |
|---|---|
| Reference candles for charts and verification | yes |
| Gap filling around receiver downtime | yes |
| Entry-timing and pacing checks | yes |
| Backfilling **ticks** for training | **no** — assume unavailable until proven |
| Warming the live signal lane | **no** — warmup is live only |

History is supplementary context. The training corpus is the live tick stream. See [IQ Model Ownership](../system/20_IQ_MODEL_OWNERSHIP.md).

---

## Discovery First

Every plausible protocol detail here is a trap. The probe must answer:

| Question | Why it matters |
|---|---|
| Which frame carries history, and which `version`? | A wrong version is silently ignored |
| Are timestamps seconds or milliseconds? | A 1000× error corrupts every bar |
| Does the response echo a request id? | If not, correlation must be FIFO per `(name, active_id)` |
| What are `count`, `to`, and `size` semantics? | Wrong pagination duplicates or skips bars |
| Is `to` inclusive of the forming bar? | The forming bar must be dropped |
| Max `count` per request, and max lookback? | Determines chunk size and coverage |
| What does the "too old" error look like? | Distinguishes empty history from a refusal |
| Must the asset be subscribed first? | A very common first-attempt failure |
| Does tick history return ticks or tick-buckets? | Changes the normalizer entirely |
| Does a direct socket evict the browser session? | Decides the default transport |

Until these are answered, no client method is written.

---

## How Discovery Runs

Two paths, used together:

| Path | What it gives |
|---|---|
| **Extension capture** (`inject.js` → `listen`) | Every frame, both directions, from `document_start` |
| **Selenium + CDP** (later) | Annotated cross-check tied to network metadata |

Selenium's CDP passthrough can only *call* commands; `Network.webSocketFrameSent` and `FrameReceived` are **events**, so they need a raw CDP socket. The extension gives the same evidence with less machinery, which is why it goes first.

### Operator session

```powershell
# 1. record every frame the page sends and receives
.\.venv\Scripts\python.exe -m tools history_data listen

# 2. one action at a time, marked before you act
.\.venv\Scripts\python.exe -m tools history_data mark page_load
.\.venv\Scripts\python.exe -m tools history_data mark scroll_1
.\.venv\Scripts\python.exe -m tools history_data mark scroll_2

# 3. Ctrl+C, then find the history request
.\.venv\Scripts\python.exe -m tools history_data review --write
```

**Scrolling the chart backwards *is* the discovery method.** Each drag makes the page send its own history request; the capture records the request and the bars that come back. Scroll two or three times — enough to see how `to` / `count` change between requests, not the whole history.

| Before a marker | After a marker |
|---|---|
| page loaded | nothing until the next mark |
| asset switched | |
| chart dragged left once | |

Markers are what make the diff readable. Without them a capture is unlabelled noise.

---

## Probe Outputs

| Output | Content |
|---|---|
| `data/capture/{session}/frames.jsonl` | every frame, direction, browser and receive timestamps |
| `data/capture/{session}/review.md` | window table, scored history candidates, sample bodies |
| `tests/fixtures/iq_frames/history/*.jsonl` | scrubbed, pinned samples |
| `tests/fixtures/iq_frames/history/MANIFEST.json` | sha256 per fixture |

Captures stay in gitignored `data/capture/`; only scrubbed frames become fixtures. Credentials are replaced with `<ssid>` before pinning.

`review` scores outgoing frames without assuming the protocol: it unwraps the broker's `sendMessage` envelope, looks for a body containing `active_id` plus any of `to` / `count` / `size` / `from`, and lists the incoming frame names seen in the same window.

### Direct probe

`history_data probe` connects straight to the broker with the local `ssid` and prints the handshake. It exists to answer two questions before client code is written: is the token valid, and what do the initial payloads look like.

It also settles a known unknown: whether a second authenticated socket evicts the browser session. If it does, the extension transport becomes the default and the direct path is limited to offline work.

---

## Confirmed Facts

_None yet. Populate only from captured fixtures._

| Fact | Fixture |
|---|---|
| — | — |

---

## Client Behaviour

The fetch layer is implemented; only the wire frame is pending.

```powershell
history_data fetch --days 30 --weekdays mon-fri --time-window 07:00-18:00
history_data fetch --start 2026-12-01 --end 2026-12-08 --resume --merge
history_data fetch --days 7 --dry-run
history_data probe --days 1,7,30
```

| Concern | Behaviour |
|---|---|
| Range | `--start/--end`, `--hours`, or `--days`; `--end` clamps to now; `--max-days` guards runaway ranges |
| Session filter | `--weekdays` and `--time-window` (UTC) skip chunks outside the window and drop rows inside it |
| Paging | walks backward from `end` until the anchor passes `start`; stops on empty, on refusal, or at `--max-pages` |
| Throttling | `--pace-seconds` between pages, `--timeout` per page |
| Resume | `checkpoint.json` records `last_successful_anchor`, so a re-run is a no-op for covered time |
| Dedupe | by `(timestamp, price)` |
| Failure | a page error is recorded and the range is marked `partial`; nothing is invented |
| Output | one CSV per range, plus a session manifest and a checkpoint |

### One open dependency

`fetch` and `probe` require the broker's history request frame, which is not discovered yet. They fail closed with an explanatory message rather than inventing a frame. `--dry-run` works regardless.

The pagination contract is deliberately narrow so the wire adapter is small:

```python
async def page(asset, *, end_ts, page_index, page_size) -> tuple[list[Tick], bool]
```

Everything above it — ranges, filters, pacing, checkpointing, dedupe, merge, split — is implemented and tested against a fake source.

---

## Provenance

Every row carries provenance.

| Value | Meaning |
|---|---|
| `live` | Derived from IQ-collected ticks |
| `broker_seed` | Retrieved from broker history |

Rules:

1. `broker_seed` never counts as `live` for warmup or readiness.
2. A candle derived from `broker_seed` must not masquerade as a tick profile.
3. Datasets keep the field; artifacts record the mix they were trained on.

---

## Why Ticks Cannot Be Backfilled

Broker history is expected to serve candles, possibly a shallow tick window. The live tick stream exists only while the receiver runs. Therefore:

- Every day without collection is lost training data.
- The dataset store is a prerequisite for the first IQ-trained artifact.
- History makes the charts complete; it does not make the dataset complete.

---

## Related Documentation

- [Dataset Store](11_DATASET_STORE.md)
- [IQ Option API](../system/19_IQ_OPTION_API.md)
- [IQ Model Ownership](../system/20_IQ_MODEL_OWNERSHIP.md)
- [Asset Identities](02_ASSET_IDENTITIES.md)
- [Active Build Plan](../planning/active-build-plan.md)

---

*Last updated: 2026-12-12*
