# Dataset Store

Status: Current

> What the history tool stores: broker candles, and the ticks derived from them.

---

## Layout

```text
data/history/assets/
└── BCHUSD-OTC/
    ├── candles-5s.csv
    └── derived-ticks.csv
```

One directory per asset. The asset name comes from the broker's own catalogue, resolved during harvest.

---

## `candles-5s.csv` — canonical

```text
start,end,open,high,low,close,volume,size,candle_id,asset,provenance
1796934060,1796934120,171.445795,171.681745,171.087415,171.112115,0.0,60,1197228,BCHUSD-OTC,broker_seed
```

| Column | Meaning |
|---|---|
| `start`, `end` | UTC epoch seconds of the bar |
| `open`, `high`, `low`, `close` | as the broker reported them (`min`/`max` on the wire) |
| `volume` | always `0` — the broker sends no volume |
| `size` | bar width in seconds (`5`, `60`, …) |
| `candle_id` | broker bar id |
| `asset` | resolved instrument name |
| `provenance` | `broker_seed` |

Dedupe key: `(start, size)`. The forming bar is never stored.

**This is the file that matters.** Derived ticks, features, and labels can all be regenerated from it.

---

## `derived-ticks.csv` — compatibility view

```text
timestamp_ms,price,asset,size,candle_start,expansion,provenance
1796934060000,171.445795,BCHUSD-OTC,60,1796934060,ohlc4-v1,candle_derived
1796934075000,171.681745,BCHUSD-OTC,60,1796934060,ohlc4-v1,candle_derived
1796934090000,171.087415,BCHUSD-OTC,60,1796934060,ohlc4-v1,candle_derived
1796934105000,171.112115,BCHUSD-OTC,60,1796934060,ohlc4-v1,candle_derived
```

Four points per bar: open, high, low, close at 0%, 25%, 50%, 75% of the bar width.

| Property | Value |
|---|---|
| Order | convention, not observation |
| Version | `ohlc4-v1` |
| Points per bar | exactly 4, never inflated |
| Dedupe key | `(timestamp_ms, price)` |

The expansion exists so the existing pipeline can consume history in tick shape. It carries no intrabar path and no tick density.

---

## Built Datasets and the Live Corpus

`data/history` is what the broker told us. Training reads two other stores:

| Path | Content | Provenance |
|---|---|---|
| `data/ticks/{asset}/{day}.csv` | normalized live ticks written by every paper/demo run | `live` |
| `data/event_datasets/{asset}/event.jsonl` | event samples built from 5s bars or the tick corpus | `broker_5s` or derived from `live` |
| `data/event_datasets/{asset}/cycle_bar.jsonl` | bar samples built from broker candles | derived from `broker_seed` |
| `data/models/{asset}/{version}.json` | trained-package manifest (asset, artifact, paper scope) | artifact |

The provenance values never merge. The [tick store](07_TICK_STORE.md) only
accepts normalized live ticks, so `candle_derived` rows cannot leak into an
event dataset.

---

## Provenance

| Value | Meaning |
|---|---|
| `broker_seed` | reported by the broker |
| `broker_5s` | a 5s broker bar expanded to four ohlc4 observations (`close-5s-v1`); structure, not tick observation |
| `candle_derived` | reconstructed from a candle |

Any downstream consumer can separate them, and must: a derived row is structure, not microstructure.

---

## What the data cannot support

| Feature family | Available from history |
|---|---|
| OHLC structure: range, body, wicks, close position, returns | yes |
| Path length, active-bar ratio (from 5s bars) | yes |
| Tick density, real tick count | no |
| POC from tick distribution | no — must come from bar geometry |
| Volume | no — always `0` |

---

## Related Documentation

- [Broker History](10_BROKER_HISTORY.md)
- [Asset Identities](02_ASSET_IDENTITIES.md)
- [Tools](../../tools/README.md)

---

*Last updated: 2026-12-13*
