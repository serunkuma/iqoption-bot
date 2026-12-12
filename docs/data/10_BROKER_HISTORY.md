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

## Probe Outputs

```powershell
.\.venv\Scripts\python.exe -m iqoption_api.probe history --active-id <id> --variants all --out data\probe\
```

| Output | Content |
|---|---|
| `data/probe/history_*.jsonl` | raw request/response pairs |
| `tests/fixtures/iq_frames/history/*.jsonl` | pinned samples |
| `tests/fixtures/iq_frames/history/MANIFEST.json` | sha256 per fixture |
| `data/probe/verdict.md` | what worked, what failed, and why |

This document is updated from `verdict.md` **only after** capture, with each fact citing the fixture hash that proves it. That convention mirrors `tools/pocket_sync.json`, which already pins source hashes.

---

## Confirmed Facts

_None yet. Populate only from captured fixtures._

| Fact | Fixture |
|---|---|
| — | — |

---

## Client Behaviour (planned, shape only)

- Paginate backwards on `to` + `count`; stop at the requested count or the broker floor.
- Drop the forming bar.
- Dedupe by bar start.
- Cache Parquet under `data/broker_history/{asset}/{size}.parquet`, keyed by day.
- Token-bucket rate limit; a `--dry-run` prints the request plan before sending.
- Retry is allowed (at-least-once); duplicates are removed by dedupe.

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
