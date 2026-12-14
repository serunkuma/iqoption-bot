# Configuration

Status: Current

> One typed JSON document, `settings.json`, configures the lane. `settings.py` validates it at startup; an unknown key, a wrong type, or an unsafe mode raises `SettingsError` and the command exits `2`.

---

## Loading

| Source | Default |
|---|---|
| Settings file | `settings.json` |
| Override | `runner.py <command> --settings <path>` |

There are no environment-variable overrides. `Settings.settings_hash()` produces a stable digest recorded in run metadata.

---

## Top Level

| Key | Values | Meaning |
|---|---|---|
| `schema_version` | `3` | Settings schema version |
| `mode` | `paper`, `demo`, or `live` | `paper` is local simulation; `demo` places Blitz orders on the demo account; `live` places real orders on `execution.live_balance_id` and needs `--i-understand-live`. |

---

## `asset`

| Key | Meaning |
|---|---|
| `symbol` | **Primary identity**, e.g. `BTCUSD_otc`. Required. |
| `active_id` | Optional override. `null` means "resolve from the asset registry". |
| `display_name` | Human-readable label, e.g. `BTC/USD OTC` |

`symbol` is how single-instrument operation is enforced. `active_id` is a wire detail that `AssetRegistry` resolves from `asset_names.json`; see [Asset Identities](../data/02_ASSET_IDENTITIES.md).

---

## `signal`

| Key | Meaning |
|---|---|
| `engine` | `cycle_driven` or `event_driven`; exactly one runs |
| `calibration_path` | That engine's overlay, e.g. `config/event_driven.us2000.trained.json` |

The overlay is intentionally small: the default calibration supplies detector bands, weights, expiry, and the asset tick size. The active US 2000 lane resolves a pinned package (`mode: trained`); the cycle rule lane needs no artifact. See [Signal Engines](21_SIGNAL_ENGINES.md).

---

## `bridge`

| Key | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | Bind address for the extension bridge |
| `port` | `8766` | WebSocket port; the extension's only endpoint |

The bridge is `iqoption_api/transport.py`. Other constants stay in `iqoption_api/ticks.py`: `STALE_AFTER_SECONDS` (5 s), `DEFAULT_QUEUE` (4096), and `CANDLE_FRAME`.

Only one process can bind the bridge, so the paper lane, `tools trade`, and `tools history_data harvest` are mutually exclusive.

---

## `execution`

| Key | Default | Validation |
|---|---|---|
| `stake` | `1.0` | Positive; fixed |
| `payout` | `null` | Required for paper mode; positive, below 5.0 |
| `max_open_trades` | `1` | Must be `1` in this slice |
| `settlement_grace_seconds` | `5.0` | Non-negative |
| `cooldown_seconds` | `0.0` | Non-negative; blocks a new order after a settlement |
| `settlement_timeout_seconds` | `180.0` | Positive; broker settlement wait after the contract |
| `shutdown_settle_seconds` | `180.0` | Positive; extra wait on shutdown |
| `min_payout` | `85` | Percent, `1..99`; the live quote must meet it in demo |
| `demo_only` | `true` | Must be `true` in demo, `false` in live |
| `live_balance_id` | `null` | Required in live mode; the exact real account id |
| `live_journal_path` | `data/trade/live-orders.jsonl` | Real order journal |
| `live_ledger_root` | `data/trade/live-ledger` | Persistent UTC-day settlement ledger |
| `kill_switch_path` | `data/trade/KILL` | Required; presence blocks every demo send |
| `payout_refresh_seconds` | `30.0` | Non-negative; `0` disables the refresh |

Paper mode fails closed when `payout` is `null`, because profit and breakeven are
undefined without it. Demo mode ignores `payout` and uses the broker quote; it
fails closed when the quote is below `min_payout`.

---

## `reporting`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Write `report.json`, `.md`, `.html` at run end |
| `markdown` | `true` | Write the Markdown report |
| `html` | `true` | Write the static HTML report |

---

## `storage`

| Key | Default | Meaning |
|---|---|---|
| `storage` | `data_root` | `data` | Base for local artifacts |
| `storage` | `run_root` | `data/runs` | Per-run journals and metadata |
| `storage` | `ledger_root` | `data/event_ledger` | candidate ledger |
| `storage` | `model_root` | `data/signal_models` | Imported or trained packages |
| `storage` | `manifest_root` | `data/models` | Manifests |
| `storage` | `history_root` | `data/history/assets` | Captured tick CSV and fetched ranges |
| `storage` | `datasets_root` | `data/event_datasets` | Built event and cycle datasets |
| `storage` | `tick_root` | `data/ticks` | Canonical live tick corpus (`provenance=live`) |
| `storage` | `payout_root` | `data/payouts` | Quoted payout history per run |

All paths are repository-relative unless absolute. `data/` is gitignored.

---

## `telemetry`

| Key | Default | Meaning |
|---|---|---|
| `heartbeat_seconds` | `5.0` | Heartbeat interval |

---

## Planned Sections

| Section | Purpose | Milestone |
|---|---|---|
| `dataset` | store root, flush thresholds | B1 |

The dataset store gets its own root under `data/dataset/`; run journals stay run-scoped.

---

## Validation Rules

1. Unknown keys and wrong types fail.
2. `mode` is `paper`, `demo`, or `live`; live requires a pinned balance id and `demo_only: false`.
3. `execution.payout` must be present for paper; demo uses the live quote.
4. `execution.demo_only` must be `true`; `min_payout` must be a percent.
5. `asset.active_id` may be `null`; it is resolved from `asset_names.json`, and ticks are rejected when neither the registry nor an override identifies the instrument.
6. Paths resolve against the repository root.

---

## Secrets

- `.env`, credentials, and account data stay local and gitignored.
- No `ssid`, token, or account identifier belongs in `settings.json`, `asset_names.json`, docs, or logs.
- Broker credentials come from the live browser session or an OS secret store, never from this file.

---

## Related Documentation

- [Runtime and Entry Point](11_RUNTIME_AND_ENTRYPOINT.md)
- [Security and Safety](06_SECURITY.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)

---

*Last updated: 2026-12-14*
