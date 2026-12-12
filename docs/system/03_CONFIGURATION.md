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
| `schema_version` | `1` | Settings schema version |
| `mode` | `paper` | Only `paper` is accepted in this slice |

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
| `calibration_path` | Event calibration overlay, e.g. `config/event_driven.btcusd.paper.json` |

The overlay is intentionally small: the vendored default calibration supplies detector bands, weights, expiry, and chain-filter defaults.

---

## `receiver`

| Key | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | Bind address |
| `port` | `8765` | WebSocket port |

Other receiver constants stay in `components/receiver.py`: `HISTORY_LIMIT` (500 raw messages per `active_id`) and `ASSET_NAMES_PATH`.

---

## `execution`

| Key | Default | Validation |
|---|---|---|
| `stake` | `1.0` | Positive |
| `payout` | `null` | Required for paper mode; positive |
| `max_open_trades` | `1` | Must be `1` in this slice |
| `settlement_grace_seconds` | `5.0` | Non-negative |
| `cooldown_seconds` | `0.0` | Non-negative |

Paper mode fails closed when `payout` is `null`, because profit and breakeven are undefined without it.

---

## `storage`

| Key | Default | Meaning |
|---|---|---|
| `storage` | `data_root` | `data` | Base for local artifacts |
| `storage` | `run_root` | `data/runs` | Per-run journals and metadata |
| `storage` | `ledger_root` | `data/event_ledger` | Vendored candidate ledger |
| `storage` | `chain_root` | `data/event_memory` | Vendored chain memory |
| `storage` | `model_root` | `data/signal_models` | Imported or trained packages |
| `storage` | `manifest_root` | `data/models` | Manifests |
| `storage` | `history_root` | `data/history/assets` | Captured tick CSV and fetched ranges |
| `storage` | `datasets_root` | `data/event_datasets` | Exported training frames |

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
| `broker` | transport, ssid source, order journal path, caps | A2/A6 |
| `dataset` | store root, flush thresholds | B1 |

The dataset store gets its own root under `data/dataset/`; run journals stay run-scoped.

---

## Validation Rules

1. Unknown keys and wrong types fail.
2. `mode` must be `paper`.
3. `execution.payout` must be present and positive.
4. `asset.active_id` may be `null`; it is resolved from `asset_names.json`, and ticks are rejected when neither the registry nor an override identifies the instrument.
5. Paths resolve against the repository root.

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

*Last updated: 2026-12-12*
