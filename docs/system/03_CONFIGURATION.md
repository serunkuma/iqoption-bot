# Configuration

Status: Current

> One typed JSON document, `settings.json`, configures the account: the bridge, the fixed stake, the execution mode, and one **lane** per traded asset. `settings.py` validates it at startup; an unknown key, a wrong type, a duplicate asset, or an unsafe mode raises `SettingsError` and the command exits `2`.

---

## Loading

| Source | Default |
|---|---|
| Settings file | `settings.json` |
| Override | `runner.py <command> --settings <path>` |

There are no environment-variable overrides. `Settings.settings_hash()` produces a stable digest of the document and every lane's calibration, recorded in run metadata.

---

## Top Level

| Key | Values | Meaning |
|---|---|---|
| `schema_version` | `4` (or `3`, the single-asset form) | Settings schema version |
| `mode` | `paper`, `demo`, or `live` | `paper` is local simulation; `demo` places Blitz orders on the demo account; `live` places real orders on `execution.live_balance_id` and needs `--i-understand-live`. |

---

## `assets`

The list of lanes. One entry per traded asset; each lane is independent for asset,
signal engine, calibration, stake, and payout, and the account is shared.

| Key | Meaning |
|---|---|
| `symbol` | **Primary identity**, e.g. `XAUUSD_op`. Required and unique. |
| `active_id` | Optional override. `null` means "resolve from the asset registry". Must be unique. |
| `display_name` | Human-readable label, e.g. `Gold / USD` |
| `signal` | Optional per-lane `{engine, calibration_path}`; falls back to the top-level `signal`. |
| `stake` | Optional per-lane stake override; falls back to `execution.stake`. |
| `payout` | Optional per-lane paper payout; falls back to `execution.payout`. |
| `schedule` | Optional weekly market-hours schedule: `timezone_offset_hours`, `entry_buffer_seconds`, and `weekly` with `mon`..`sun` lists of `[start, end]` local times. The watchdog idles a scheduled-closed lane and entries are blocked inside the buffer before close. `23:59` is treated as end-of-day. |

`Settings` keeps `asset` and `signal` as the **primary** lane (the first entry), so
single-asset tools (`tools trade`, `tools signal`, `runner.py replay`) keep working.
`Settings.with_lane(symbol)` returns the whole document viewed as one lane.

A `payout` below a lane's calibration `payout_floor` is refused at startup: the lane
would abstain on every candidate, which looks like a quiet market.

`schema_version: 3` with a singular `asset` and `signal` is still accepted and becomes
a one-lane document. `asset` and `assets` together is an error.

---

## `signal`

| Key | Meaning |
|---|---|
| `engine` | `cycle_driven` or `event_driven`; exactly one runs per lane |
| `calibration_path` | That engine's overlay, e.g. `config/event_driven.us2000.trained.json` |

The overlay is intentionally small: the default calibration supplies detector bands, weights, expiry, and the asset tick sizes. Every configured lane now has its own trained overlay:
`config/event_driven.us2000.trained.json`, `config/event_driven.xauusd.trained.json`,
`config/event_driven.usspx500.trained.json`, `config/event_driven.usoil.trained.json`, and
`config/event_driven.dxy.trained.json`. `config/event_driven.manual.json` remains the
shared source for the measured tick and pip sizes of the non-traditional instruments
(`USSPX500_N`, `USOUSD_op`, `DXY`). See [Signal Engines](21_SIGNAL_ENGINES.md).

Every lane's overlay must define `min_tick_sizes` **and** `pip_sizes` for that lane's
symbol, or the lane refuses to start. ```Min tick size``` is the observed price
quantum, not a guess: measure it from the stored corpus (see
[Broker History](../data/10_BROKER_HISTORY.md)) before adding an asset.

---

## `bridge`

| Key | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | Bind address for the extension bridge |
| `port` | `8766` | WebSocket port; one port per account/Chrome profile (profile setting must match; `settings.demo.json` uses `8767`) |

The bridge is `iqoption_api/transport.py`. Other constants stay in `iqoption_api/ticks.py`: `STALE_AFTER_SECONDS` (5 s), `DEFAULT_QUEUE` (4096), and `CANDLE_FRAME`.

One process binds each bridge port and receives frames from **every open IQ tab in that
Chrome profile**. A subscription filters that stream by `active_id`, and a command is sent
back to exactly one tab — the one whose chart streams the asset. Only one process can
bind a port, so the lane, `tools trade`, and `tools history_data harvest` sharing that
port are mutually exclusive. Different accounts/profiles use different ports (extension
popup top **Bridge port** card, explicit selection required before connecting; connects
to `ws://127.0.0.1:<port>`).

---

## `execution`

| Key | Default | Validation |
|---|---|---|
| `stake` | `1.0` | Positive; fixed unless `execution.martingale.enabled` |
| `payout` | `null` | Required for paper mode unless every lane sets its own; positive, below 5.0 |
| `max_open_trades` | `1` | Account-wide cap; `1 .. number of lanes` |
| `max_open_trades_per_asset` | `1` | Per-asset cap; `1 .. max_open_trades` |
| `settlement_grace_seconds` | `5.0` | Non-negative |
| `cooldown_seconds` | `0.0` | Non-negative; blocks a new order after a settlement |
| `settlement_timeout_seconds` | `180.0` | Positive; broker settlement wait after the contract |
| `shutdown_settle_seconds` | `180.0` | Positive; extra wait on shutdown |
| `min_payout` | `85` | Percent, `1..99`; the live quote must meet it in demo |
| `demo_only` | `true` | Must be `true` in demo, `false` in live |
| `signal_only` | `false` | Emit/journal signals and hypothetical risk without placing paper/demo/live orders; works for manual and trained engines; `runner.py paper --signal-only` overrides |
| `live_balance_id` | `null` | Required in live mode; the exact real account id |
| `live_journal_path` | `data/trade/live-orders.jsonl` | Real order journal |
| `live_ledger_root` | `data/trade/live-ledger` | Persistent UTC-day settlement ledger, with a `by_asset` breakdown |
| `demo_balance_id` | `null` | Optional pinned type-4 demo balance id (for example `108121381`) |
| `demo_journal_path` | `data/trade/orders.jsonl` | Demo order journal; use one per demo account |
| `kill_switch_path` | `data/trade/KILL` | Required; presence blocks every demo and live send |
| `payout_refresh_seconds` | `30.0` | Non-negative; `0` disables the refresh |
| `payout_max_age_seconds` | `90.0` | Positive; a stale quote is re-requested before an order |
| `martingale` | disabled | Optional recovery ladder: `enabled` (bool, default `false`), `payout_rate` (default `0.86`, must not exceed the effective payout floor), `max_level` (positive int, default `3`; any depth), `amounts` (`level_1..level_N`, positive and strictly increasing; `level_1 == stake`), `on_bust` (`reset` default or `halt`), `halt_scope` (`lane` default or `account`, used when `on_bust=halt`). A draw keeps the current level/streak. When enabled, lane stake overrides must equal `level_1` |
| `dynamic_stake` | disabled | Optional conviction-scaled stake (mutually exclusive with `martingale`): `enabled`, `max_multiplier` (>= 1, default 2.0), `max_stake` (optional, >= stake), `max_stake_pct_balance` (0..1, 0 disables), `stake_step` (positive, default 0.01). Base stake is the minimum; requires `playbook.enabled` |

Paper mode fails closed when `payout` is `null`, because profit and breakeven are
undefined without it. Demo mode ignores `payout` and uses the broker quote; it
fails closed when the quote is below `min_payout`.

`tools martingale calc|set|show|reset` owns the ladder arithmetic, settings
edits, and persisted per-asset streak state. See [tools/martingale/README.md](../../tools/martingale/README.md).

## `playbook`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Enable the runtime playbook matcher; false means mode `off` |
| `version` | `v1` | Frozen bundle under `config/playbooks/{version}/`, hash-verified |
| `mode` | `off` | `off`, `shadow` (log decisions only), or `enforce` (gate signals) |
| `policy_path` | `config/playbooks/matcher-policy.json` | Separate matcher-policy overlay (derived features, extra vetoes, sizing bands/conviction) |
| `scorecard_path` | `null` | Optional separate scorecard override; pinned by hash in decisions |
| `allow_statuses` | `["validated"]` | Playbook statuses permitted to pass under `enforce`; `watch` remains shadow-only by default |

## `manual`

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Enable preloaded manual calibration profiles and router for manual-mode lanes |
| `profiles_path` | `config/manual_profiles.json` | Registry of profile overlays; loaded/validated/hashed once at run start |
| `active_profile` | `null` | Fixed profile for the run when `auto_route` is false (defaults to registry default) |
| `auto_route` | `false` | Deterministically select a preloaded profile from causal structure facts; selection is journaled |
| `hysteresis_seconds` | `300.0` | Minimum time between automatic profile switches |

Settings, matcher policy, scorecard, and frozen bundle are snapshotted at run
start and never change mid-run. Dynamic stake reads the matcher decision, so
`execution.dynamic_stake.enabled` requires `playbook.enabled`.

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
| `storage` | `decision_root` | `data/decisions` | Append-only decision journal and labels per run |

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
7. Every lane needs a `symbol`, a distinct `symbol` and `active_id`, and a calibration file that defines its tick and pip size.
8. `max_open_trades` cannot exceed the number of lanes, and `max_open_trades_per_asset` cannot exceed `max_open_trades`.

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
