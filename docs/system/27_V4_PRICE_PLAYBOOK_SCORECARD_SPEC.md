# V4 Price-Only Playbook and Scorecard Spec

Status: Current

> Asset-specific, price-only v4 research layer for fixed 60-second Blitz: 5-second
> price bars, causal price-only features, exact tick timing, discovery-only
> calibration, untouched synthetic/live validation, and fail-closed no-trade
> behavior. This is a research watch bundle, **not** a production edge.

---

## Branch role and V5 path

v4 is the **demo-watch tradeable branch**: it is the only playbook branch wired
to place orders, and only in the explicit demo sandbox with
`allow_watch_families: true`. Production/live remains fail-closed.

The v3 event/context branch remains the research/testing ground and improves as
frozen versioned bundles (`v3.1`, `v3.2`, ...). The next playbook + scorecard
candidate is the **V5 Playbook + Scorecard**, which must beat v4 on matched
untouched evidence before any demo promotion. See
[Playbook Branching and Versioning Policy](../planning/playbook-branching-policy.md)
and [V5 Playbook + Scorecard Context](../planning/v5-playbook-scorecard-context.md) and
[V6 Signal Engine Architecture](../planning/v6-signal-engine-architecture.md).

**Expiry scope:** expanded 2/3/5-minute expiries were tabled and are **not**
implemented; v4, v3, and the v5 playbook/scorecard plan remain on fixed
60-second Blitz.

---

## 1. Scope and honest result

Context: the asset-neutral v3 bundle (`config/playbooks/v3/`) showed
`validation_failed` on the two live days (`AUC 0.5195`, selected EV `-0.0507`,
all families excluded). V4 keeps the same fixed 60-second Blitz expiry and the
current 17-asset catalog, but narrows to **price-only** inputs (5-second bars
and price ticks) and allows asset-specific layers. New raw broker channels
(spread, volume, `traders-mood`, secondary `candles-generated`) are explicitly
deferred to v5.

Implemented:

- `engines/signal/event_driven/playbook_v4.py`: 5s price-bar loader, causal
  price features, exact 60s Blitz tick resolution, asset-specific rule
  simulator, deterministic scorecards, EV bands, fail-closed candidate
  evaluation, multi-asset frozen bundle build/verify/explain/replay.
- Frozen bundle `config/playbooks/v4/` covering **all 17 catalog assets** with
  **127 setup families** (39 `watch`, 88 `excluded`): six base templates for
  every asset plus 25 supplemental templates for the seven assets whose base
  templates produced no watch family.
- CLI `python -m tools playbook_v4 {build,verify,explain,simulate}`.
- Report under `data/analysis/v6/v4_playbook_scorecard_report.{json,md}`.
- Tests `tests/test_playbook_v4.py`, `tests/test_price_v4_runtime.py`.

Result for the frozen bundle (admitted trades; per-family thresholds fit on
synthetic bars `<= 2026-12-14`; validation synthetic `2026-12-15/16`; live
validation includes `2026-12-17/18` and partial `2026-12-19`; payouts resolved
per asset from live payout logs or model metadata):

- **Base six templates** applied to all 17 assets: fresh `ret_24` overbought
  fade, fast `ret_12` overbought fade, EMA overbought fade, RSI overbought
  fade, EMA oversold bounce, RSI oversold bounce.
- **Base watch families** exist for 10 assets: AXY has four watch families
  (same six-family layer as before), UK100_N has two, and US2000_N, XAUUSD_op,
  USOUSD_op, DOTUSD_OTC, LTCUSD_OTC, ETHUSD_OTC, FR40_N, XPTUSD_OTC each have
  one. The other seven assets had zero base watch families.
- **Supplemental templates** cover SOLUSD_OTC (4 watch), TRON_OTC (1 watch),
  HK33_N (4 watch), COFFEE_OTC (4 watch), EU50_N (4 watch), GER30_N (4 watch),
  and BTCUSD_op (4 watch). They add 60s price-only breakout / breakdown /
  bounce hypotheses; thresholds and calibration are still fit on discovery
  only, but template selection used a retrospective 580-rule-per-asset scan.
- **Total:** 127 families: 39 `watch`, 88 `excluded`; every asset has at least
  one `watch` family for explicit demo-watch evaluation.

The bundle is **not** validated:

- Live support per family is tiny (many families have single-digit or low-teens
  admitted live trades across two days), far below the 100-event gate, and
  bootstrap EV lower bounds cross zero.
- The research scan covered `580` rules per asset = `9,860` rules; every
  family's multiplicity-adjusted p-value is `1.0` after a Bonferroni bound.
- Payouts are mixed: several OTC assets have live payout logs; AXY, the index
  CFDs, and BTCUSD_op rely on model metadata or defaults and are not live-
  verified (`payout_verified_live=false`).
- The 7 OTC assets are non-`collect_only` for the explicit `tournament3`
  `signal_v6` live pilot; the other 7 non-OTC lanes remain `collect_only: true`
  in official `settings.json`, and the bundle's global `lane_tradable=false`.
- Supplemental family selection was informed by the retrospective scan, so it
  is explicitly research/demo-watch evidence rather than an untouched holdout.
- Synthetic ticks are OHLC-derived (broker candles), not independent real
  ticks; they are useful discovery/validation proxies only.

Frozen manifest: `evidence_status = "insufficient_validation"`,
`production_ready = false`, `promotion.status = "rejected"`, with 39 `watch`
families and 88 `excluded` families. Scoring fails closed in production/live
mode. An explicit **demo-only** runtime adapter (`engine: price_v4`) is wired
for the local `settings.test.json` sandbox so each asset's enabled watch
families can place real demo Blitz orders and collect outcome/failure data;
live and production paths remain unchanged and fail-closed.

---

## 2. Price data and causality

- **Bars**: synthetic bars come from `data/history/assets/{asset}/candles-5s.csv`
  (canonical broker candles); live bars are 5-second buckets of
  `data/ticks/{asset}/{UTC-day}.csv`. Only live bars complete by the last
  observed tick are used.
- **Ticks**: synthetic ticks come from
  `data/history/assets/{asset}/synthetic-5s-ticks.csv`; live ticks come from the
  canonical tick store. Synthetic ticks are derived from the same candles and
  are not counted as independent live proof.
- **Features (`v4.0.0-price5s`)**: returns over contiguous 5s horizons
  (`ret_2`..`ret_288`), return volatility, `rsi_12/36/72`, `zclose_36/72/288`,
  `ema_diff_12_72`, `atr_12/36/72`, `mom_v72`. Returns and rolling windows
  require exact 5-second spacing; bars across a gap produce NaN rather than
  silently joining non-adjacent bars. All features at bar `i` use bars `<= i`
  only.
- **Signal clock**: the bar is known at its close (`bar_ts + 5s`). No future bar
  or label is read by feature/scoring code.

---

## 3. Exact 60-second Blitz simulation contract

- Signal at bar close `signal_ts = bar_ts + 5s`.
- Side is the family direction (`PUT = -1`, `CALL = +1`).
- Entry is the first tick at/after `signal_ts + latency` (default `0.3s`),
  rejecting if the gap exceeds `2.0s`.
- Expiry is the first tick at/after `signal_ts + 60.0 + latency`, rejecting if
  the gap exceeds `2.0s`.
- Outcome from entry/exit prices: win `+payout`, loss `-1`, exact tie/draw `0`
  (never mapped to a direction).
- Schedule gating uses the asset `schedule` from `settings.json`
  (`entry_allowed(signal_ts)`; closed/pre-close blocked).
- Quiet/freshness: the current bar meets the family condition and no earlier
  qualifying bar occurred within `quiet_seconds` (300s).
- Cooldown: no executed entry within `cooldown_seconds` (300s).
- Missing ticks/stale gaps produce no trade rather than a fabricated fill.

---

## 4. Playbook, scorecard, and out-of-trade behavior

`config/playbooks/v4/` layout:

| File | Contents |
|---|---|
| `playbook.json` | schema `4.0.0`, asset layers/families, setup rules, vetos, no-trade policy, evidence status |
| `scorecard.json` | deterministic axes, cut points, Beta-Binomial probability lookup by total score |
| `bands.json` | EV admission bands (`ev_negative` deny; positive bands allow with caps) |
| `examples/worked_example.json` | one recorded discovery trade with features/state and reproduced evaluation |
| `manifest.json` | hashes, split definitions, data tails, gates, multiplicity audit, validation metrics, promotion status |

17-asset layers (127 families):

- Each family declares its own setup feature, operator, side, threshold
  quantile, and family-local scorecard axes/cut points; `scorecard.json` stores
  the primary block at top level and a per-family `families` map keyed by
  unique `v4-<asset>-<name>` family IDs.
- Base families cover overbought PUT fades (`ret_24`, `ret_12`,
  `ema_diff_12_72`, `rsi_72`) and oversold CALL bounces (`ema_diff_12_72`,
  `rsi_72`). Supplemental families add other horizons (`ret_2`..`ret_288`,
  `zclose_*`, `vol_*`, `ema_diff`, `rsi_36/72`) and momentum CALL/PUT
  breakdown/breakout hypotheses for the seven assets that lacked a base watch
  family.
- For each family, axis `overextension` (setup feature, max 2 points) uses the
  discovery setup median and 80th/20th percentile cuts; axis
  `momentum_stretch` (RSI/EMA, max 1 point) uses the discovery setup median
  cut. Low-direction axes use `maximum` cuts and score larger for more extreme
  low values.
- Each family has its own Beta(2, 2) probability table by total score fit on
  discovery setup trades; score 0 is denied by the EV band, scores 1-3 are
  calibrated from discovery wins/losses.
- Family status is data-derived: `watch` only when discovery, synthetic
  validation, and live admitted EV are all positive and production gates fail;
  in this build 39 families are `watch` and 88 are `excluded`.
- The scorecards and bands are deterministic and can be reproduced with
  `explain` for any family. Asset-layer gates, payout source, tradability, and
  watch family IDs are recorded under `manifest.asset_layers`.

`evaluate_v4_candidate` stays out unless all apply: known/non-excluded family,
setup matched, fresh extreme, cooldown clear, schedule entry allowed, finite
calibration/payout, EV band allows, and (when
`require_production_evidence=True`) the bundle is `holdout_positive` and ready.
Every failure returns `admission="deny"` with canonical reasons.

---

## 5. Build and validation gates

`python -m tools playbook_v4 build` (no `--asset`/`--assets` = every lane in
`settings.json`; `--asset SYMBOL` or `--assets A,B` builds a subset):

1. Loads 5s bars/ticks and computes features per asset.
2. For each family in the asset's preset (six base templates plus any
   supplemental templates; use `--single-family --asset X --feature ...
   --threshold-quantile ...` for one custom setup), takes the discovery
   synthetic distribution (`<= 2026-12-14`) and derives its threshold from the
   configured quantile.
3. Simulates each base rule on discovery trades with exact ticks; derives its
   family-local scorecard axis cuts and Beta-shrunk probability calibration
   from discovery only.
4. Simulates setup and admitted trades per family on discovery, synthetic
   validation (`2026-12-15/16`), all live days, and combined validation.
5. Computes bootstrap block EV CIs (1,800s blocks), trades/hour from observed
   open hours, per-day metrics, Binomial p-values, and Bonferroni-adjusted
   p-value per family over `--search-family-size` (default 9,860 = 17 assets x
   580 research rules).
6. Freezes the multi-asset, multi-family bundle (`manifest.assets`,
   `manifest.asset_layers`, `manifest.families`) and writes JSON/Markdown
   reports.

Production gates in the frozen manifest: aggregate gates require every family
to pass discovery/synthetic/live event counts, minimum live days, positive EV
across splits, positive bootstrap CI lower bounds, multiplicity-adjusted
significance, live-verified payout, and a tradable lane. Per-family gates and
multiplicity are recorded under `manifest.families`; per-asset gates and watch
family IDs under `manifest.asset_layers`. Every asset fails at least live
support / CI / multiplicity / payout verification / tradability, so overall
`production_ready=false`.

---

## 6. Commands

```powershell
# Rebuild and freeze the all-asset candidate bundle + reports
.\.venv\Scripts\python.exe -m tools playbook_v4 build

# Build one asset or a subset (optional)
.\.venv\Scripts\python.exe -m tools playbook_v4 build --asset AXY
.\.venv\Scripts\python.exe -m tools playbook_v4 build --assets AXY,US2000_N

# Verify bundle hashes/schema
.\.venv\Scripts\python.exe -m tools playbook_v4 verify

# Research-mode explanation (allowed score/EV) and fail-closed production mode
.\.venv\Scripts\python.exe -m tools playbook_v4 explain
.\.venv\Scripts\python.exe -m tools playbook_v4 explain --require-evidence

# Re-run exact replay simulation and rewrite report
.\.venv\Scripts\python.exe -m tools playbook_v4 simulate
```

---

## 7. Demo watch runtime wiring

`engines/signal/price_v4.py` adds the `price_v4` signal engine used by the
local `settings.test.json` demo sandbox. It builds 5-second bars internally from
incoming live ticks, waits for 73 contiguous bars (both scorecard axes usable),
evaluates the same frozen bundle at each bar close for that lane's asset, and
emits normal `Signal` objects for the existing demo `BlitzExecutionEngine`.
Trade records retain the v4 family, score, probability/EV, band, features,
bundle identity, and evidence status under `signal_context.v4`.

Signal-set configuration for the all-asset sandbox (empty `enabled_families`
selects every bundle family with status `watch`/`production` for each asset):

```json
{
  "engine": "price_v4",
  "mode": "v4",
  "payout_floor": 0.84,
  "playbook_bundle": "config/playbooks/v4",
  "allow_watch_families": true,
  "enabled_families": [],
  "disabled_families": []
}
```

Safety rules:

- `allow_watch_families: true` is accepted **only for demo accounts**; live
  accounts reject it and require production/holdout evidence.
- `enabled_families` / `disabled_families` let the operator enable or disable
  named bundle families at startup without editing the frozen bundle; unknown or
  conflicting family names fail closed, as does disabling every family. A
  family list is asset-scoped: every named family must belong to the lane's
  asset.
- The runtime still requires setup, freshness, cooldown, schedule entry, fresh
  payout quote, EV-band admission, and risk/execution guards.
- `dynamic_stake` is rejected for price_v4 lanes; fixed or martingale stake
  modes remain available through the normal account risk layer.
- In the local `settings.test.json` sandbox all 17 lanes are non-collect-only,
  the `demo` account uses `price_v4`, fixed $3 stake, `max_open_trades: 17`,
  one position per asset. Because the catalog exceeds the 10-lane per-runner
  limit, run the static lane sets concurrently on the same demo daemon.

```powershell
.\.venv\Scripts\python.exe -m tools bridge start demo --test
.\.venv\Scripts\python.exe runner.py check demo --test --lane-set non_otc
.\.venv\Scripts\python.exe runner.py check demo --test --lane-set otc
.\.venv\Scripts\python.exe runner.py demo --test --lane-set non_otc
.\.venv\Scripts\python.exe runner.py demo --test --lane-set otc
```

This is a real demo-order learning run for all 39 watch families, not a
promotion: the frozen bundle remains `production_ready=false`, and
`--require-evidence` still denies admission.

---

## 8. Relationship to v3 and v5

- `config/playbooks/v3/` is untouched; v3 remains the event-level
  asset-neutral outcome-derived bundle and its CLI/tools stay available for
  inspection. It is not deleted or overwritten.
- V4 is a separate price-only, asset-specific research branch. It does not
  import v3 feature/calibration code; production/live paths remain fail-closed
  and unchanged, while the demo-only `price_v4` adapter is the explicit watch
  trial.
- V5 next research: expanded data collection for true bid/ask/spread and
  volume where available (owner coverage note: OTC assets have no volume;
  `BTCUSD_op` is the only non-OTC asset without volume; missing volume is
  explicit/unavailable, never zero-filled), plus `traders-mood`, secondary
  `candles-generated`, and forward live confirmation. Expanded expiries stay
  tabled. Do not promote any asset/family until forward, payout-verified,
  tradable evidence clears the gates.

---

## Related Documentation

- [V6 V3 Playbook and Scorecard Spec](26_V6_V3_PLAYBOOK_SCORECARD_SPEC.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [Tools](../../tools/README.md)
