# Configuration

Status: Current

> One typed JSON document, `settings.json` (schema 5), configures global **lanes**, named **signal sets**, and named **accounts**. `settings.py` validates it at load; an unknown key, a wrong type, a duplicate lane, an unknown account/signal set, or an unsafe mode raises `SettingsError` and the command exits `2`. `settings.test.json` is a local gitignored full copy selected by runner `--test`.

---

## Loading and Account Resolution

| Source | Default |
|---|---|
| Runner settings file | `settings.json`; `--test` selects `settings.test.json` |
| Tools settings file | `settings.json` (positional account where account state is needed) |
| Settings override | none; there is no `--settings` flag |

`load_settings(path, account=name, repo_root=root)` resolves one account into the runtime view (`mode`, `lanes` with resolved signal settings, `execution` with account risk, `bridge` with the account port, `manual` for manual sets). `account` may be omitted by offline tools (first declared account). Unknown accounts fail with the list of known accounts. Replay forces paper mode. `Settings.settings_hash()` hashes the source document plus every referenced profile, scoring file, and trained manifest.

Runtime modifiers (`runner.py`): `<account>` normal trading (`demo`/`live` by account kind); `--paper` local settlement with the account's lanes/risk (`mode=paper`); `--signal-only` journals signals/risk with no orders; `--paper` and `--signal-only` are mutually exclusive. `--test` exists only on runner commands. Tools take the account positionally where needed (`tools trade balance tournament2`, `tools martingale show tournament2`, `tools history_data harvest demo`).

---

## Top Level

| Key | Meaning |
|---|---|
| `schema_version` | `5`; old schema 3/4 documents are rejected |
| `lanes[]` | Global traded assets, shared by every account |
| `signal_sets.<name>` | Named signal-engine configuration selectable per account |
| `accounts.<name>` | Named trading environments (`live`, `tournament1`, `tournament2`, `tournament3`, `demo`) |
| `bridge` | `host` (`127.0.0.1`); ports live on accounts |
| `execution` | Shared execution defaults (payout, floor, timings, global kill switch) |
| `playbook` | Static global matcher config (`off`/`shadow`/`enforce`; policy and bundle) |
| `storage`, `telemetry`, `reporting` | Artifact roots, heartbeat, report output |

---

## `lanes`

| Key | Meaning |
|---|---|
| `symbol` | **Primary identity**, e.g. `US2000_N`. Required and unique. |
| `active_id` | Optional override; resolved from the asset registry when null. Unique. |
| `display_name` | Human-readable label. |
| `min_tick_size` | Smallest positive price step measured from that asset's own live tick store; overrides calibration fallback maps. |
| `pip_size` | Round display/score scale on top of `min_tick_size`. |
| `schedule` | Optional weekly market-hours schedule: `timezone_offset_hours`, `entry_buffer_seconds`, and `weekly` (`mon`..`sun`) lists of `[start, end]` local times. Scheduled closures idle the lane without stopping others; entries are blocked in the buffer before close. |
| `collect_only` | Optional boolean (default `false`). A collect-only lane subscribes to live ticks and writes the shared tick store (`data/ticks/{symbol}/{UTC-day}.csv`, `provenance=live`) without requiring a profile/risk profile, running a signal engine, or placing orders. |

Every account uses the same lanes. `Settings.symbols`, `lane(symbol)`, `with_lane(symbol)`, and the primary `asset`/`signal` views are derived from them. Committed lanes are the 17-lane catalog: the three trading lanes (`US2000_N`, `XAUUSD_op`, `USOUSD_op`) plus 14 collect-only lanes (`DOTUSD_OTC`, `LTCUSD_OTC`, `SOLUSD_OTC`, `ETHUSD_OTC`, `TRON_OTC`, `HK33_N`, `XPTUSD_OTC`, `COFFEE_OTC`, `EU50_N`, `FR40_N`, `GER30_N`, `UK100_N`, `AXY`, `BTCUSD_op`). All 17 lanes carry measured `min_tick_size`/`pip_size` from their live tick store (collect-only lanes still need a validated profile before trading). Collect-only symbols are excluded from `signal_sets` profile/package requirement checks. Shared tick writes across concurrent account runners are serialized by the single-writer `CollectionLease` (`data/trade/collector.lock`).

---

## `signal_sets`

| Key | Meaning |
|---|---|
| `engine` | `event_driven` or `cycle_driven` |
| `mode` | `trained`, `manual`, or `rule` |
| `payout_floor` | Set-level floor (default 0.86); with `execution.payout` checked at lane build |
| `reentry_chain` | Set-level chain name (`none`, `chainA`..`chainG`) |
| `signal_cooldown_seconds` | Set-level cooldown (default 60s when omitted by a calibration) |
| `packages` | Trained set: `symbol -> manifest path`; every lane needs a manifest unless `calibration_path` is given |
| `profiles` | Manual set: `symbol -> pinned static profile path` (mirrors trained `packages`); resolved once per lane at startup |
| `risk_profiles` | Trained set: `symbol -> pinned static risk profile path` (`condition_risk` envelope); required for every event-driven trained lane |
| `calibration_path` | Direct calibration file for legacy/rule/cycle sets |

Committed sets:

- `manual` (active for every committed account): `mode: manual`, static `profiles` pinned to `config/manual/{XAUUSD_op,US2000_N,USOUSD_op}/aggressive.json`.
- `trained_v4`: retained for legacy trained mode; `mode: trained`, `reentry_chain: chainG`, `signal_cooldown_seconds: 60`, paper-scope `packages` for the four active lanes (`data/models/{asset}/v4.json`) plus `risk_profiles` (`config/risk/{asset}/risk-v1.json`).
- `trained_v4_live`: retained legacy live-scope trained set (`reentry_chain: chainF`, live-scope `packages` and the same pinned `risk_profiles`); a live account expects `promotion_scope: live` even under `--paper`; a demo account expects `paper`.

Trained risk profiles (`config/risk/{asset}/risk-v1.json`) are pinned per asset in `signal_sets.<trained>.risk_profiles`; every event-driven trained lane requires one and fails closed at startup if missing/invalid. They carry the same `condition_risk` schema used by manual profiles: hierarchical `volatility.state` / `+auction_state.label` / `+walk_relation` conditions with `allow` / `cautious` / `wait`, condition drawdown/streak limits, and shadow recovery. Trained `cautious` policies use probability + expected-value floors (no manual score curve) and force fixed stake / no ladder or dynamic amplification. The discovery-derived v1 profiles remain pinned; refine them with out-of-sample v5 package decisions at promotion time.

Trained tier profiles (`config/risk/{asset}/{conservative,balanced,aggressive}.json`) reuse the risk-profile format with optional `tier` (`conservative`/`balanced`/`aggressive`), `admission` (`min_probability`, `min_expected_value`), and profile-level `signal_cooldown_seconds` (overrides the signal-set cooldown when present). Tiers change only admission, condition-risk envelope, and cooldown; package, canonical 8-band table, account stake mode, martingale ladder, and position limits are unchanged. Effective admission threshold is `max(package filter threshold, admission.min_probability)`; `min_probability` must not be below the payout break-even (`1 / (1 + payout)`) and below-break-even profiles fail closed at calibration/lane build. Build tier profiles with `tools signal tier-profiles --package <manifest> --dataset <v5-dataset> --write` (add `--base-risk` to derive condition risk from an existing profile); generated files are dry-run unless `--write` is passed. Tier selection is static per run through the account's pinned `signal_set`/risk profile; there is no mid-run tier switch. Tier identity, profile ID, effective floor, and cooldown are recorded in run metadata, `runner.py check`, decision journals, and v5 model receipts.

Manual configuration (`config/manual/`):

| File | Contents |
|---|---|
| `{asset}/search-policy.json` | Frozen per-asset v2 search/validation policy for all five assets: discovery/holdout/live split dates, tier constraints, calibration/offset rules, fixed canonical break-even ladder, search grid, ranking, schedule-aware active-hour coverage (source synthetic tick corpus for discovery/holdout, live tick store for live validation) |
| `{asset}/{conservative,balanced,aggressive}.json` | Feasible v2 profile outputs written by `tools manual search-profiles`; profile-only writes, never edits `settings.json` |

All pre-v2 gold profile files and the legacy `scoring.json` fit config were deleted. Each asset has its own frozen policy under `config/manual/{asset}/search-policy.json`; `tools manual check-search --asset <asset>` is the read-only preflight. The v2 search (`tools manual search-profiles`) uses `family_offset_mode: stable` (family offsets selected across day-blocked folds, accepted only when the same nonzero sign/value recurs in at least 3 folds, support spans >=3 discovery days, and Brier gain >=0.002; otherwise the family offset is forced 0), fits a profile-local `calibration` on discovery day-blocked OOF (Beta-Binomial/PAVA score table), then searches condition actions, risk budgets, gates, cooldowns, and fixed canonical 8-band thresholds under hard tier constraints. It never sets profile thresholds below break-even and reports infeasibility rather than relaxing the rule. Active hours are schedule-aware: discovery/holdout coverage comes from the asset's source synthetic tick corpus and live validation from the asset tick store; only scheduled-open UTC hours with at least one tick count. Search writes profiles only (never `settings.json`); validation is read-only. Preflight audit requires the final table to reach break-even, OOF high-tail (`p >= 0.537634`) support of >=30 decided rows across >=2 discovery days, realized OOF high-tail win rate >= break-even, and stable offsets. The five-asset preflight currently passes for all five assets; each asset's search/validation results live under `data/analysis/manual/{asset}/`.

A v2 manual profile owns only the v2 fields: `calibration` (asset-specific `probabilities_by_total` + `family_offsets`), canonical `probability_bands` + `band_derivation`, context gate, `signal_cooldown_seconds`, all ten `allowed_families`, `condition_risk`, and `fit_metadata`. There is **no registry, router, auto-route, hysteresis, or mid-run profile switching**; any pinned profile is loaded once and never swapped. Condition risk may change *runtime risk state* (`allow` / `cautious` / `wait`, drawdown/streak breach, shadow recovery) but never the profile, calibration, or wiring.

`condition_risk` keys are causal hierarchical conditions: `volatility.state`, then `+auction_state.label`, then `+walk_relation` (aligned/against/ranged). `wait` blocks new entries and records hypothetical 60s shadow outcomes; `cautious` raises probability/EV floors, forces fixed-only stake (no ladder/dynamic amplification), and extends cooldown; `allow` trades normally. Realized condition drawdown/losing-streak breaches move a condition to wait; recovery requires a shadow posterior confidence threshold. The v2 search selects profiles on discovery OOF only with tier limits: conservative 10-15 trades/h, DD $12/streak 5; balanced 12-18/h, DD $22/streak 7; aggressive 12-24/h, DD $35/streak 9; minimum 300 OOF decided trades; holdout minimum 220/260/300; live report-only warning below 30 decided trades. Promotion is manual.

```powershell
.\.venv\Scripts\python.exe -m tools manual check-search --asset XAUUSD_op
.\.venv\Scripts\python.exe -m tools manual search-profiles --asset XAUUSD_op
.\.venv\Scripts\python.exe -m tools manual validate-profiles --asset XAUUSD_op
```


## `accounts`

| Key | Meaning |
|---|---|
| `kind` | `demo` or `live`; derives the demo-only execution flag and package scope expectations |
| `balance_id` | Required positive pinned id (committed; demo `108121381`, live `12633665`, tournament1 `1178575504`, tournament2 `1178610277`, tournament3 `1178610290`) |
| `bridge_port` | Required 1..65535; bridge port for this account/Chrome profile |
| `signal_set` | Required name declared in `signal_sets` |
| `stake`, `stake_mode` | Positive stake and `fixed`/`martingale`/`dynamic` (must agree with risk blocks) |
| `min_payout` | Optional account-level payout floor percent override (`1..99`; defaults to `execution.min_payout`) |
| `max_open_trades`, `max_open_trades_per_asset` | `1..len(lanes)` and `<= max_open_trades` |
| `journal_path`, `day_ledger_root` | Per-account broker order journal and persistent UTC-day ledger root |
| `kill_switch_path` | Optional per-account kill file; global kill switch also checked |
| `martingale` | Optional ladder: `enabled` (default false), `payout_rate` (0.86, must not exceed floor), `max_level` (>=1), `amounts` (`level_1..level_N`, strictly increasing; `level_1 == stake`), `on_bust` (`reset`/`halt`), `halt_scope` (`lane`/`account`), `scope` (`lane` default or `account` shared across all trading lanes; persisted key `{mode}:{account}:ACCOUNT`) |
| `dynamic_stake` | Optional conviction sizing, mutually exclusive with martingale: `enabled`, `max_multiplier` (>=1, default 2.0), `max_stake` (>= stake), `max_stake_pct_balance` (0..1), `stake_step` (positive); supported by `event_driven` matcher signals and by `signal_v6` self-contained sizing decisions (not `price_v4`) |

Committed accounts (`live`, `tournament1`, `tournament2`, and `demo` use `signal_set: manual`; `tournament3` uses `signal_set: signal_v6_otc` for the explicit 7-OTC live pilot):

- `demo` (PRACTICE ACCOUNT): kind `demo`, balance `108121381`, port `8777`, stake `1`, fixed, max open 4 (1 per asset), journal `data/trade/demo-orders.jsonl`, day ledger `data/trade/demo-ledger`.
- `live` (REAL ACCOUNT): kind `live`, balance `12633665`, port `8766`, stake `1`, fixed, max open 1 (1 per asset), journal `data/trade/live-orders.jsonl`, day ledger `data/trade/live-ledger`.
- `tournament1` (old live1 / New Year Global Tournament): kind `live`, balance `1178575504`, port `8767`, stake `1`, fixed, max open 2 (1 per asset), journal `data/trade/tournament1-orders.jsonl`, day ledger `data/trade/tournament1-ledger`.
- `tournament2` (TOURNAMENT IQ LAUNCH): kind `live`, balance `1178610277`, port `8768`, account-level martingale `stake: 3`, ladder `$3/$7/$15/$33` (`max_level: 4`, `payout_rate: 0.86`, full exposure `$58`, `on_bust: reset`, `scope: account`), `dynamic_stake` disabled (mutually exclusive), max open 4 (1 per asset), journal `data/trade/tournament2-orders.jsonl`, day ledger `data/trade/tournament2-ledger`.
- `tournament3` (TOURNAMENT WEEKEND TREAT): kind `live`, balance `1178610290`, port `8769`, `signal_set: signal_v6_otc` (trained, `live_pilot_accounts: ["tournament3"]`, all 7 OTC packages `insufficient_validation`), dynamic stake base `$5` with `max_multiplier: 2.0` / `max_stake: $10`, `max_open_trades: 7` (1 per asset), account `min_payout: 84`, journal `data/trade/tournament3-orders.jsonl`, day ledger `data/trade/tournament3-ledger`.

DXY was removed from the active lanes because no feasible manual profile exists and manual accounts require a pinned profile for every lane.

Order records are per account; ticks (`data/ticks`), candidates, and decisions (`data/decisions`) are shared by asset. Martingale state keys include mode/account in `data/trade/martingale-state.json`; `scope: account` uses one shared `ACCOUNT` key across lanes, while `scope: lane` uses the asset symbol.

---

## `bridge`

| Key | Default | Meaning |
|---|---|---|
| `host` | required (`127.0.0.1`) | Bind address for the extension bridge |

Ports are declared per account (`accounts.<name>.bridge_port`). One process binds each port and receives frames from every open IQ tab in that Chrome profile; a subscription filters by `active_id` and a command goes to exactly one owning tab. The staleness window (`STALE_AFTER_SECONDS = 5`) and queue depth (`DEFAULT_QUEUE = 4096`) are fixed in `iqoption_api/ticks.py` and not configurable. The extension requires an explicit per-profile bridge port (`live` 8766, `tournament1` 8767, `tournament2` 8768, `tournament3` 8769, `demo` 8777).

---

## Shared `execution`

| Key | Default | Validation |
|---|---|---|
| `payout` | `null` | Required for paper mode; positive, below 5.0; lane floor checked at lane build |
| `min_payout` | `85` | Integer percent `1..99`; broker quote must meet it on demo/live |
| `settlement_grace_seconds` | `5.0` | Non-negative |
| `cooldown_seconds` | `0.0` | Non-negative |
| `settlement_timeout_seconds` | `180.0` | Positive |
| `shutdown_settle_seconds` | `180.0` | Positive |
| `payout_refresh_seconds` | `30.0` | Non-negative |
| `payout_max_age_seconds` | `90.0` | Positive |
| `kill_switch_path` | `data/trade/KILL` | Global kill switch; broker starts refuse when present |

`--signal-only` sets `execution.signal_only` on the runtime view. Signal-only never sends orders; it records hypothetical 60s settlements so fixed/martingale/dynamic risk sequences advance for journaling. Dynamic stake requires `playbook.enabled` with `shadow` or `enforce`, caps at balance and broker limits, and is exclusive with martingale.

---

## `playbook`

| Key | Meaning |
|---|---|
| `enabled`, `mode`, `version` | Static matcher config; mode `off`/`shadow`/`enforce`; bundle `v2` only (hard cut) |
| `policy_path` | Default `config/playbooks/matcher-policy.json` (v2 canonical 8 probability bands, derived features, vetoes, conviction weights) |
| `scorecard_path` | Optional v2 scorecard override pinned by hash |
| `allow_statuses` | Default `["production"]`; allowed statuses `production`/`watch`/`excluded` |

The active frozen v2 bundle lives at `config/playbooks/v2/`: `playbook.json` (ten production family rules; no shared `score_offset` or evidence), `scorecard.json` (six deterministic point axes, 15 max; no probability table), `bands.json` (canonical 8-band schema and neutral break-even fallback derivation), and `manifest.json` (hashes include `bands.json`; neutral provenance). `config/playbooks/matcher-policy.json` carries the neutral global 8-band fallback; pinned manual profiles own their own asset-specific calibration block (day-blocked OOF Beta-Binomial/PAVA table + family offsets) and per-profile thresholds never below break-even. Legacy v1 files remain only as historical artifacts and are rejected by the runtime.

Canonical 8-band admission/cap vocabulary (thresholds shown are the global fallback; the gold v2 table max is below break-even so global fallback denies rubric candidates until profiles pin their own thresholds):

| Band | Min probability | Admission | Dynamic cap |
|---|---:|---|---:|
| `below_breakeven` | `0.0` | deny | `1.0` |
| `edge_low_1` | `0.537634` | allow_fixed | `1.0` |
| `edge_low_2` | `0.555` | allow_fixed | `1.0` |
| `edge_low_3` | `0.57` | allow_fixed | `1.0` |
| `edge_moderate_1` | `0.585` | allow | `1.25` |
| `edge_moderate_2` | `0.60` | allow | `1.5` |
| `edge_high_1` | `0.62` | allow | `1.75` |
| `edge_high_2` | `0.65` | allow | `2.0` |

Manual mode is hard-gated by its active 8-band table: `below_breakeven` or unknown probability denies; `edge_low_*` bands are fixed-stake only; profile `edge_low_1` can never be below break-even. Manual probability comes from the pinned profile's `calibration` block: component points -> axis points (0-15) -> profile family offset -> profile `probabilities_by_total` lookup; EV/edge are computed after probability and `risk_expectancy` is not a scorecard input. The journal records playbook/scorecard/bands hashes, profile calibration id/hash, axis points, total/effective score, probability, bands/cap, and condition state. Trained mode keeps its regression package probability as the primary gate; a rubric probability is journaled separately when a profile calibration is available, and the active 8-band table caps dynamic stake. Shadow playbook mode is order-neutral; only `enforce` uses scorecard ranking and conflict gates.

---

## `storage`, `telemetry`, `reporting`

- `storage`: `data_root`, `run_root`, `ledger_root`, `model_root`, `manifest_root`, `history_root`, `datasets_root`, `tick_root`, `payout_root`, `decision_root` (decision journal default `data/decisions`).
- `telemetry.heartbeat_seconds`: heartbeat interval.
- `reporting.enabled`, `markdown`, `html`: run report outputs.

Routes: every live/paper/demo run appends normalized ticks to `data/ticks/{asset}/{UTC-day}.csv` (`provenance=live`); decision rows/labels go to `data/decisions/{source}/{run_id}/` with `probability_band` and 60s labels (per-lane working files under `lanes/{asset}/`; merged single chronological files at shutdown; labels repaired from `data/ticks/{asset}` with `tools labels repair`); order journals and day ledgers are per account as above.

No secrets beyond owner-approved balance ids: credentials, tokens, and SSIDs never belong in `settings.json`, `asset_names.json`, docs, fixtures, or logs. `settings.test.json` is gitignored.
