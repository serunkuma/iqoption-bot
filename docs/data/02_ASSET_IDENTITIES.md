# Asset Identities and Metadata

Status: Current

> The asset **name** is the identity. The broker's numeric `active_id` is a wire detail, resolved through a captured catalogue. This document defines the registry, its provenance, and the lookup rules.

---

## Why the name is the key

| Layer | Keys on |
|---|---|
| Settings (`asset.symbol`) | name |
| Event calibration (`min_tick_sizes`, `pip_sizes`) | name |
| Signal package manifest (`asset`) | name |
| Dataset partitions (`data/history/assets/{name}/`) | name |
| Broker socket frames | numeric `active_id` |

Only the socket speaks ids. Everything that a human reads or configures speaks names, so ids must be resolved, never configured as the primary key.

Ids are also re-listed by the broker from time to time. A config pinned to an id can silently point at a different instrument; a config pinned to a name fails loudly instead.

---

## `asset_names.json`

The registry lives at the repository root and is **generated from a capture**, never hand-guessed.

```json
{
  "76": {
    "name": "BTCUSD_otc",
    "display_name": "BTC/USD OTC",
    "type": "",
    "is_open": true
  }
}
```

The legacy string form is still accepted, so a partially populated file keeps working:

```json
{ "76": "BTCUSD_otc" }
```

### Rules

- Keys are `active_id` strings.
- A string value is the name.
- An object value must carry a non-empty `name`; `display_name`, `type`, and `is_open` are optional.
- The name is matched case-insensitively.
- `iqoption_api/ticks.py` uses it for log labels and `IQClient.subscribe()` uses it to resolve a symbol to an `active_id`; the engine uses it to resolve identity.

---

## Provenance

The mapping comes from the instrument catalogue the broker sends after the handshake, and is resolved automatically during harvest.

```powershell
# scrolling captures the catalogue along with the bars
.\.venv\Scripts\python.exe -m tools history_data harvest
```

Harvest scans captured **incoming** frames and finds every list of objects that
carries an id-like key (`active_id`, `asset_id`, `id`) and a name-like key
(`name`, `symbol`, `ticker`). It does not assume a frame name, so a renamed frame
still resolves.

The frame that can answer for the configured symbol is chosen over any larger
frame, and same-family frames (`underlying-list` + `underlying-list-changed`) are
merged, because the broker splits the catalogue across snapshots and deltas.

---

## Lookup Rules

`engines/market/assets.py::AssetRegistry` provides the translation:

| Call | Result |
|---|---|
| `id_for(name)` | `active_id` or `None` |
| `name_for(active_id)` | canonical name or `None` |
| `display_name(active_id)` | display label, falling back to the name |
| `matches(active_id, symbol)` | token-based identity check |

### Token matching

Names are compared **by token**, not by substring. A name is split on
non-alphanumerics, so `BTCUSD-OTC-op` becomes `{btcusd, otc, op}`.

| Candidate | Symbol | Match |
|---|---|---|
| `BTCUSD-OTC-op` | `BTCUSD_otc` | yes — every symbol token present, `op` is allowed extra |
| `BTCUSD` | `BTCUSD_otc` | **no** — the `otc` token is missing; different instrument |
| `BTCUSD-XL` | `BTCUSD_otc` | **no** — an unrelated token disqualifies |

This matters: a plain `BTCUSD` contract is not the OTC instrument, and accepting
it would attribute the wrong prices to the configured symbol.

### Catalogue selection

Harvest selects the frame that can answer for the configured
symbol, never the largest list:

1. a frame whose entries contain the symbol wins over any larger frame;
2. frames of the same family (`underlying-list` + `underlying-list-changed`) are
   merged, because the broker splits the catalogue across snapshots and deltas;
3. the capture's own candle stream is checked, so you can see whether the
   resolved id was actually ticking.

If the symbol is absent from every candidate, nothing is written unless
`--force` is passed.

### Tick filtering

`normalize_tick` resolves the payload's `active_id` and rejects the frame when it
does not belong to the configured symbol:

| Situation | Result |
|---|---|
| id in the registry, name matches `asset.symbol` | accepted |
| id in the registry, name differs | `asset_mismatch` |
| id not in the registry, `asset.active_id` set | accepted only if the ids match |
| id not in the registry, no expected id | `asset_unresolved` |

The registry wins over a stale `asset.active_id`, so a pinned id cannot override
the catalogue.

---

## Settings

```json
"asset": {
  "symbol": "BTCUSD_otc",
  "active_id": null,
  "display_name": "BTC/USD OTC"
}
```

| Key | Meaning |
|---|---|
| `symbol` | **Primary identity.** Required. |
| `active_id` | Optional override; resolved from the registry when `null` |
| `display_name` | Human label only |

`active_id: null` is the normal state. Capture resolves it from the registry, and
fails closed with an actionable message if neither the registry nor the override
can identify the instrument.

---

## Identity Fields in the Payload

The bridge still recognises these fields for log formatting only:

`symbol`, `ticker`, `asset`, `asset_name`, `active_name`, `instrument`,
`instrument_name`, `underlying`, `name`.

They are inconsistent across frame types and are **not** a catalogue. The
registry is.

---

## Related Documentation

- [Tick Stream Contract](01_TICK_STREAM.md)
- [Dataset Store](11_DATASET_STORE.md)
- [Broker History](10_BROKER_HISTORY.md)
- [Tools](../../tools/README.md)

---

*Last updated: 2026-12-14*
