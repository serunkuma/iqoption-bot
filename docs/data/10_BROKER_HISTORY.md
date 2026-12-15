# Broker History

Status: Current

> How past candles are collected: scroll the chart, and the page's own history requests become the data.

---

## Why scrolling works

The chart fetches history itself. Each drag left sends a `get-candles` request and the broker answers with bars. We do not have to invent a request — we record the ones the page already makes.

```text
you scroll
  → page sends:  {"name":"sendMessage","request_id":"84",
                  "msg":{"name":"get-candles","body":{"active_id":2148,"size":5,...}}}
  → broker replies: {"request_id":"84","name":"candles",
                     "msg":{"candles":[{"from":...,"open":...,...}]}}
  → harvest pairs them by request_id and stores the bars
```

The response echoes `request_id`, so pairing is exact — no guessing, no ordering assumptions.

---

## The session

```powershell
.\.venv\Scripts\python.exe -m tools history_data harvest
```

| Step | What happens |
|---|---|
| 1 | listener starts on `ws://127.0.0.1:<bridge.port>` (default `8766`) |
| 2 | you set the timeframe and scroll left |
| 3 | a counter shows frames and candle responses arriving |
| 4 | `Ctrl+C` |
| 5 | bars are paired, named, stored, and derived into ticks |

Nothing else to run.

---

## What the wire gives

| Field | Note |
|---|---|
| `from`, `to` | UTC epoch seconds |
| `open`, `close`, `min`, `max` | `min`/`max` are low/high |
| `id` | broker bar id |
| `volume` | **always `0`** — measured across 5 283 history bars and 404 live frames |
| `size` | from the request body, e.g. `5` or `60` |

The forming bar (`to` in the future) is dropped: it is incomplete.

---

## Timeframe trade-off

| Timeframe | Span per scroll | Use |
|---|---|---|
| 5s | days | detailed structure, derived ticks, path-length features |
| 1m | weeks | deeper history, and the reference for validating the 5s rollup |

Capture both when you want depth and detail: they are stored as `candles-5s.csv` and `candles-60s.csv` for the same asset.

---

## Validation

When a capture contains both 5s and 60s bars for the same asset, harvest aggregates 12 × 5s and compares against the broker's own 60s bar:

```text
validate : BCHUSD-OTC 5s->60s 12/12 exact
```

A mismatch means the bars are misaligned or the expansion is wrong — find out before training on it.

---

## Time windows

`harvest` accepts a window so you can keep only the period you care about.

```powershell
history_data harvest --from friday-close          # the weekend gap to now
history_data harvest --from yesterday
history_data harvest --last 12h
history_data harvest --from 2026-12-01 --to 2026-12-08
```

| Name | Resolves to (UTC) |
|---|---|
| `now`, `today`, `yesterday` | that instant or day start |
| `monday` … `sunday` | 00:00 of the most recent such day |
| `friday-close` | most recent Friday 22:00 |
| `weekend` | most recent Saturday 00:00 |
| `asia`, `london`, `newyork` | session start (00:00, 07:00, 13:00) |
| `12h`, `2d` | duration before now |

`--from <window>` takes its start; `--to <window>` takes its end. The end defaults to now, and a future end is clamped.

The report always prints the window in UTC **and** local time plus the coverage achieved, so a short scrollback is visible rather than assumed.

```text
window   : 2026-12-12 00:00:00 -> 2026-12-13 09:12:30 UTC
           2026-12-12 03:00:00 -> 2026-12-13 12:12:30 local
requested: 33h 12m
captured : 59% of the requested window
```

Filtering is additive: bars already stored are never removed.

---

## Limits

- **Depth is whatever the platform serves.** The report shows the oldest bar reached; scroll further or switch timeframe for more.
- **No ticks.** History is bars. Tick density cannot be recovered from it.
- **No volume.** The field exists and is always zero.
- **Overlapping windows repeat bars.** Harvest dedupes by `(start, size)`, so re-scrolling is harmless.

---

## Related Documentation

- [Dataset Store](11_DATASET_STORE.md)
- [Asset Identities](02_ASSET_IDENTITIES.md)
- [Tools](../../tools/README.md)

---

*Last updated: 2026-12-13*
