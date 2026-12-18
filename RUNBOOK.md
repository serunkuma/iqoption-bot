# RUNBOOK: Operating IQ Option Bot

Status: Current

> Five accounts, one document, one persistent bridge daemon per account/port, and a 17-lane catalog. `runner.py demo|live|tournament1|tournament2|tournament3` trades the selected pinned account using a lane selection (max 10 lanes): `--lane-set NAME_OR_PATH` (optionally with repeatable/comma-separated `--exclude SYMBOL`), `--lanes A,B,C`, or repeatable `--lane A --lane B`. `--exclude` applies only to `--lane-set`; excluded symbols must be in the selected lane set, cannot remove every lane, and remove the asset from that runner only (the lane-set file and daemon catalog collection are unchanged). All accounts currently use the `manual` signal set. `--paper` settles locally with the account's risk; `--signal-only` journals signals/risk without orders; `--test` swaps to the local untracked `settings.test.json` sandbox.

---

## Core Rules

1. **Documentation is authority.** Read `AGENTS.md` before changing or operating the system.
2. **The account is the environment.** `settings.json` schema 5 declares the global catalog of 17 lanes (3 trading with pinned manual profiles + 14 `collect_only` lanes), named signal sets, static lane sets under `config/lane_sets/`, and the `live`, `tournament1`, `tournament2`, `tournament3`, and `demo` accounts. There is no `--settings` flag and no live confirmation flag; a live account command sends real orders.
3. **Live is pinned.** Every account pins its balance id; a wrong type is refused. There is no loss cap; every live settlement is recorded in the account's day ledger (`data/trade/<account>-ledger/`). Never widen the pin.
4. **Check the status label.** Only follow docs marked `Status: Current`.
5. **Use the virtual environment.** Never run bare `python`.
6. **Do not commit secrets beyond the owner-approved balance ids.** Credentials, tokens, and SSIDs stay local. `settings.test.json` is gitignored.
7. **Treat captured data as sensitive.**

---

## Accounts

| Account | Kind | Bridge port | Signal set | Stake / risk | Max open | Records |
|---|---|---|---|---|---|---|
| `demo` (PRACTICE ACCOUNT) | demo | `8777` | `manual` | fixed $1 | 4 (1 per asset) | `data/trade/demo-orders.jsonl`, `data/trade/demo-ledger/` |
| `live` (REAL ACCOUNT) | live | `8766` | `manual` | fixed $1 | 1 (1 per asset) | `data/trade/live-orders.jsonl`, `data/trade/live-ledger/` |
| `tournament1` (old live1 / New Year Global Tournament) | live | `8767` | `manual` | fixed $1 | 2 (1 per asset) | `data/trade/tournament1-orders.jsonl`, `data/trade/tournament1-ledger/` |
| `tournament2` (TOURNAMENT IQ LAUNCH) | live | `8768` | `manual` | account-level martingale $3/$7/$15/$33 (max 4, reset bust) | 3 configured (clamped to selected trading lanes, 1 per asset) | `data/trade/tournament2-orders.jsonl`, `data/trade/tournament2-ledger/` |
| `tournament3` (TOURNAMENT WEEKEND TREAT) | live | `8769` | `manual` | fixed $1 | 4 (1 per asset) | `data/trade/tournament3-orders.jsonl`, `data/trade/tournament3-ledger/` |

All accounts use the same global catalog of 17 lanes: 10 non-OTC (`EU50_N`, `FR40_N`, `GER30_N`, `UK100_N`, `HK33_N`, `US2000_N`, `XAUUSD_op`, `USOUSD_op`, `AXY`, `BTCUSD_op`) and 7 OTC (`DOTUSD_OTC`, `LTCUSD_OTC`, `SOLUSD_OTC`, `ETHUSD_OTC`, `TRON_OTC`, `XPTUSD_OTC`, `COFFEE_OTC`). Only `US2000_N`, `XAUUSD_op`, and `USOUSD_op` are trading lanes with pinned aggressive manual profiles; the 14 new lanes are `collect_only: true` (no profile, no orders). `US30_N`, `US100_N`, and `DXY` were dropped from active lanes; archived data/configs remain. Static lane sets `config/lane_sets/non_otc.json` (10 lanes, 3 trading) and `otc.json` (7 lanes, all collect-only) select lanes referencing catalog symbols; every runner takes at most 10 lanes. The bridge daemon (`bridge_daemon.py`) is auto-started per account/port by the first runner or tool and stays alive until explicit `python -m tools bridge stop [account]`. It owns the extension WebSocket, fans frames to runners by `active_id`, routes commands to one owning tab, collects every configured catalog asset it sees streaming into `data/ticks/{asset}/{UTC-day}.csv` (`provenance=live`) with per-asset leases, and hosts the account coordinator (shared orders/max-open/martingale state/ledger/journal). Each configured asset needs its own open chart in the matching Chrome profile; multiple tabs/runners can share one daemon port. Ticks are shared by asset; each runner lane writes its own candidate ledger/decision journal under `data/{event_ledger,decisions}/{mode}/{run_id}/lanes/{asset}/` and consolidates them into single chronological session files at graceful shutdown; order journals and day ledgers are per account. Historical multi-lane labels can be rebuilt from `data/ticks/{asset}` with `python -m tools labels repair --apply` (dry-run default, backups under `data/backups/label_repair/`).

---

## Runtime Commands

```powershell
# Normal trading (sends Blitz orders; no confirmation flag)
.\.venv\Scripts\python.exe runner.py demo
.\.venv\Scripts\python.exe runner.py live

# Local paper settlement using the account's lanes and risk
.\.venv\Scripts\python.exe runner.py demo --paper
.\.venv\Scripts\python.exe runner.py live --paper

# Signal-only: journal signals and risk; no orders; hypothetical 60s settlements
.\.venv\Scripts\python.exe runner.py demo --signal-only
.\.venv\Scripts\python.exe runner.py live --signal-only

# Bounded session: stops cleanly after 10 minutes
.\.venv\Scripts\python.exe runner.py demo --paper --seconds 600

# Local untracked sandbox (settings.test.json)
.\.venv\Scripts\python.exe runner.py check demo --test
.\.venv\Scripts\python.exe runner.py demo --test

# 17-lane catalog: select <=10 lanes per runner (two runners can share tournament2 on 8768)
.\.venv\Scripts\python.exe runner.py tournament2 --lane-set non_otc
.\.venv\Scripts\python.exe runner.py tournament2 --lane-set otc
.\.venv\Scripts\python.exe runner.py tournament2 --lane-set otc --exclude ETHUSD_OTC
.\.venv\Scripts\python.exe runner.py check tournament2 --lane-set non_otc --exclude AXY,UK100_N
.\.venv\Scripts\python.exe runner.py check tournament2 --lanes US2000_N,XAUUSD_op,USOUSD_op
.\.venv\Scripts\python.exe runner.py check tournament2 --lane US2000_N --lane XAUUSD_op

# Daemon lifecycle (auto-started by runner/tools; only explicit stop exits it)
.\.venv\Scripts\python.exe -m tools bridge status
.\.venv\Scripts\python.exe -m tools bridge start tournament2
.\.venv\Scripts\python.exe -m tools bridge stop tournament2

# Bare runner lists known accounts and exits non-zero; bare run with 17-lane catalog fails
.\.venv\Scripts\python.exe runner.py
```

`--paper` and `--signal-only` are mutually exclusive parameters on the account command. Normal trading is the default when neither is passed. Ctrl+C waits for the broker settlement of every open lane, bounded by the contract plus `execution.shutdown_settle_seconds`; a second Ctrl+C forces exit. A global kill switch (`data/trade/KILL`) and optional per-account kill file stop broker starts.

### Runner lifecycle, ports, and graceful stop

- The account/port daemon owns the extension WebSocket; one or more runners and tools connect as daemon clients (`IQ_RUNNER` protocol) and do not bind the port. A second runner on the same account/port and a different lane set is supported and shares the account coordinator.
- Active runners register per run under `data/trade/active-runners/<port>/<run>.json` with `account`, `pid`, `port`, `run_id`, `lane_set`, `excluded_lanes`, `lanes`, `mode`, `status`, and heartbeat age; the entry is removed on graceful exit. `tools runner status` lists every run and lane set. `--exclude` requires `--lane-set` and fails closed on unknown/not-selected/duplicate/empty symbols or when every lane is excluded; the excluded asset has no runner lane, orders, or collect-only worker, while the lane-set file/SHA-256 and daemon catalog tick collection are unchanged.
- `tools runner stop <account>` writes `data/trade/<account>.stop`, which every runner for that account heartbeat consumes and performs normal graceful shutdown (settle open trades, write final status/report). The marker stays until the next run start so one exiting runner cannot erase it for others. `tools runner stop --all` writes global `data/trade/STOP`. Extension `IQ_CONTROL stop` from the popup broadcasts to all connected runners on the daemon port and writes the account stop marker.
- `KILL` blocks new orders; `STOP`/`<account>.stop` stop runner processes cleanly; the daemon itself stays alive until `tools bridge stop`. The extension popup shows the runner identity, a multi-run list (`runner_runs` with lane sets/halt state), and aggregated daemon collection/halt state; **Stop account runners** sends `IQ_CONTROL stop`.
- Canonical tick collection lives in the daemon for all configured catalog assets it sees streaming (even lanes no runner selected), with per-asset leases under `data/trade/asset-collectors/` across account daemons. Runner-side tick stores are read-only in daemon mode. The popup **Data collection** card shows daemon collection totals and per-asset status, ticks, written rows, and last-tick age.

```powershell
.\.venv\Scripts\python.exe -m tools runner status
.\.venv\Scripts\python.exe -m tools runner stop tournament2
```

### The `settings.test.json` sandbox

`--test` selects the local full-copy `settings.test.json` (gitignored) instead of `settings.json` on runner commands (`run`, `check`, `asset-discover`, `replay`). Same accounts, ports, and records; edit it for experimental stakes or to point an account at another signal set (for example `manual`). Tools always read `settings.json`.

### Pre-flight

```powershell
# Confirm the account balance / quote (positional account)
.\.venv\Scripts\python.exe -m tools trade balance tournament2
.\.venv\Scripts\python.exe -m tools trade quote tournament2 --asset US2000_N

# Validate the account, lanes, signal set, packages, playbook, and executor
.\.venv\Scripts\python.exe runner.py check live
.\.venv\Scripts\python.exe runner.py check demo
.\.venv\Scripts\python.exe runner.py check tournament2 --test
```

`check` prints one line per trading lane (engine, mode, tick size, payout floor, package scope, calibration/signal set, schedule state, playbook mode) plus one line per collect-only lane (active_id, collect-only mode, schedule state). It fails closed if a profile, calibration, or schedule is invalid. `tournament2` has four trading lanes with four concurrent slots and account-level martingale stakes `$3/$7/$15/$33` (max level 4, reset on bust); the other live accounts use fixed $1. Collect-only lanes add no trading slot. Manual-profile holdout/live evidence is not proven and `live` still awaits its planned max-2-consecutive-loss guard.

### Live/session notes

- `mode` is `live` for live/tournament accounts, `demo` for `demo`, and `paper` for `--paper` or replay. `--signal-only` keeps the account kind and sets `execution_policy=signal_only`.
- Order journals and day ledgers are per account; `tools report` reads the broker journal path recorded in `run.json`.
- A lane that cannot be quoted refuses the whole run (`start()` fails closed); every trading lane must be tradable at start.
- When the most recent 8 contiguous completed live one-minute candles exist in `data/ticks/{asset}` ending immediately before the current minute, a trading lane seeds from those real live tick profiles and skips the normal ~7-8 minute warm-up. Missing minutes, gaps, or new lanes fall back to broker-seed history then normal live warm-up. Collect-only lanes always start collecting immediately.
- `--test` on a live account can place real orders at the test file's risk. Verify `settings.test.json` before using it on a live/tournament account.

---

## Trading Tools

```powershell
# Balance, positions, quote
.\.venv\Scripts\python.exe -m tools trade balance demo
.\.venv\Scripts\python.exe -m tools trade positions demo
.\.venv\Scripts\python.exe -m tools trade quote demo --asset US2000_N

# Print the exact buy frame and send nothing
.\.venv\Scripts\python.exe -m tools trade buy demo --asset US2000_N --direction call --dry-run

# One order and wait for settlement (stake/size explicit)
.\.venv\Scripts\python.exe -m tools trade buy demo --asset US2000_N --direction call --stake 1 --size 60 --watch

# Settle an order placed earlier
.\.venv\Scripts\python.exe -m tools trade watch demo --option-id <id>

# Explain a recorded frame log
.\.venv\Scripts\python.exe -m tools trade inspect demo
.\.venv\Scripts\python.exe -m tools trade inspect demo --names
.\.venv\Scripts\python.exe -m tools trade inspect demo --payout
```

Safety: pinned balance, one position per asset, account max-open and stake caps, kill switch, intent journaled before send, no retry of a buy, stale price refused. `--dry-run` prints the frame and sends nothing. `--log-frames` writes received frames under `data/trade/`.

---

## Martingale and Risk

Martingale is opt-in per account (`accounts.<name>.martingale`, 86% floor, `amounts.level_1 == stake`, contiguous increasing ladder, `max_level`, `on_bust=reset|halt`, `halt_scope=lane|account`, `scope=lane|account`, `max_concurrent_trades` default 3); fixed stake is the default. `scope: account` shares one ladder across all trading lanes in the account; `scope: lane` keeps one independent per asset. Account-scope concurrency: only the first trade admitted while the account is flat is the ladder-bearing anchor; while that anchor is open, additional trades (up to `min(account max_open_trades, martingale.max_concurrent_trades)`) are fixed base-stake one-offs at `martingale_level=1` and their settlements never alter the ladder. Cautious-condition trades are always fixed base-stake one-offs and never mutate the ladder. A cautious trade while flat does not occupy the anchor; the next normal trade can still be the ladder anchor. Draws hold the level/streak; a ladder-anchor loss advances the rung or bust-resets/halts per config. Ladder state is never carried across runs: coordinator startup and graceful runner shutdown reset both account and lane scopes to level 1; state is persisted at `data/trade/martingale-state.json` and transitions are audited in `data/trade/{account}-martingale.jsonl`. The three `edge_low_*` probability bands are fixed only; dynamic stake amplification applies at `edge_moderate_1` (cap 1.25), `edge_moderate_2` (cap 1.5), `edge_high_1` (cap 1.75), and `edge_high_2` (cap 2.0). Fixed/martingale/dynamic are mutually exclusive and the base stake is the floor. Dynamic stake requires `playbook.enabled` with `shadow` or `enforce` and never exceeds available balance.

```powershell
# Calculate a ladder without writing files
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1 --max-level 5 --balance 8.06

# Configure an account in settings.json (backup + atomic validate/write)
.\.venv\Scripts\python.exe -m tools martingale set tournament2 --stake 5 --enable --dry-run
.\.venv\Scripts\python.exe -m tools martingale set tournament2 --stake 3 --max-level 4 --scope account --max-concurrent-trades 3 --enable --dry-run
.\.venv\Scripts\python.exe -m tools martingale show tournament2
.\.venv\Scripts\python.exe -m tools martingale reset tournament2 --asset US2000_N
```

Persisted ladder state lives in `data/trade/martingale-state.json`; keys include mode/account (`scope: account` uses the shared `ACCOUNT` key, `scope: lane` uses the asset). A draw keeps the level and loss streak. With `on_bust=reset` the ladder resets to level 1; `halt` stops the lane (`halt_scope=lane`) or account (`halt_scope=account`). Neither scope carries level across runs: startup and graceful shutdown reset ladders to level 1. Each admission/settlement/reset is recorded in `data/trade/{account}-martingale.jsonl` with token, kind (`ladder`, `concurrent_one_off`, `cautious_one_off`), generation, stake, level before/after, and ladder effect (`level_up`, `win`, `ignored_concurrent_one_off`, `ignored_cautious_one_off`, etc.).

---

## Manual Mode and Probability Bands

Manual configuration lives in `config/manual/`:

- `{asset}/search-policy.json`: frozen per-asset v2 search/validation policy (for the searched assets; DXY has no feasible manual profile).
- `{asset}/{conservative,balanced,aggressive}.json`: feasible v2 profiles written by the discovery-only search; profile-only writes, never edits `settings.json`. No router/auto-route/hysteresis or mid-run profile switching; no manual profile is pinned in the committed `settings.json`.

To run manual mode, set an account's `signal_set` to `manual` (in `settings.json` or `settings.test.json`), then validate and run:

```powershell
.\.venv\Scripts\python.exe runner.py check demo --test
.\.venv\Scripts\python.exe runner.py demo --test --signal-only
```

The v2 hard cut uses a deterministic probability chain: integer scorecard
component points (five axes, max 15) -> profile family offset -> asset-specific
profile `calibration.probabilities_by_total` lookup table -> canonical 8-band
table. The shared scorecard/playbook bundle is neutral; asset calibration lives
in each profile. v2 thresholds are per manual profile / trained risk profile;
`config/playbooks/matcher-policy.json` carries the global fallback. Reproduce any candidate with:

```powershell
.\.venv\Scripts\python.exe -m tools playbook explain --input config\playbooks\v2\examples\worked_example.json
```

Probability bands (`config/playbooks/matcher-policy.json`) are the single admission vocabulary:

| Band | Min probability (global fallback) | Admission | Dynamic cap |
|---|---:|---|---:|
| `below_breakeven` | 0.0 | deny | 1.0 |
| `edge_low_1` | 0.537634 (breakeven at 0.86) | allow, fixed stake only | 1.0 |
| `edge_low_2` | 0.555 | allow, fixed stake only | 1.0 |
| `edge_low_3` | 0.57 | allow, fixed stake only | 1.0 |
| `edge_moderate_1` | 0.585 | allow | 1.25 |
| `edge_moderate_2` | 0.60 | allow | 1.5 |
| `edge_high_1` | 0.62 | allow | 1.75 |
| `edge_high_2` | 0.65 | allow | 2.0 |

Manual mode is hard-gated by the active 8-band table: `below_breakeven` or unknown probability is denied; `edge_low_*` is fixed-only. Manual probability is the v2 scorecard table lookup. Manual accounts therefore need the playbook matcher enabled (`shadow` or `enforce`); `playbook.mode: off` denies every manual candidate. Trained mode keeps its package filter threshold as the primary gate plus any pinned tier admission floor/EV; the band is still journaled (`probability_band`) and caps dynamic stake. Trained tier profiles (`config/risk/{asset}/{conservative,balanced,aggressive}.json`, generated by `tools signal tier-profiles`) change only admission, `condition_risk`, and `signal_cooldown_seconds`; floors must clear payout break-even and tiers stay static per run. Existing trained `risk-v1` profiles are unchanged and consume the global 8-band fallback until new ones pin their own thresholds. Shadow playbook mode is order-neutral; only `enforce` uses scorecard ranking/conflict gates. The old 5-point probability bucket is gone; journals carry `probability_band`, the full playbook/scorecard reproduction trail, and 60s labels.

Walk/replay/compare manual decisions (no account):

```powershell
.\.venv\Scripts\python.exe -m tools manual journal --run latest --format md
.\.venv\Scripts\python.exe -m tools manual walk --run latest --asset US2000_N --reveal
.\.venv\Scripts\python.exe -m tools manual compare --run latest --model v4 --threshold 0.5376
.\.venv\Scripts\python.exe -m tools manual replay --run latest --asset US2000_N --write
.\.venv\Scripts\python.exe -m tools manual backtest --run latest --asset US2000_N --stake-mode fixed
.\.venv\Scripts\python.exe -m tools manual dataset --run latest --output data\event_datasets\manual\latest.jsonl
```

Replay writes per-lane journals under `data/decisions/replay/{run_id}/lanes/{asset}/` and consolidates them to `data/decisions/replay/{run_id}/decisions.jsonl`; journal/compare/backtest/dataset merge replay rows with the run's auto rows.

---

## Data Collection

History is collected on demand from an account's Chrome profile: open the chart, scroll, run `harvest <account>`, press Ctrl+C.

```powershell
# harvest using the account's bridge host/port
.\.venv\Scripts\python.exe -m tools history_data harvest demo

# what is stored (no account)
.\.venv\Scripts\python.exe -m tools history_data status
```

Output: `data/history/assets/{asset}/candles-{size}s.csv` (`broker_seed`) and `derived-ticks.csv` (`candle_derived`). Use `--from yesterday`, `--from friday-close`, `--last 12h` as needed. One process/bridge port at a time; the extension profile must match the account's port (`live` 8766, `tournament1` 8767, `tournament2` 8768, `tournament3` 8769, `demo` 8777).

---

## Other Tools (No Account Needed)

```powershell
# Signal datasets / training / evaluation (reads settings.json paths)
.\.venv\Scripts\python.exe -m tools signal dataset --engine event_driven --asset US2000_N
.\.venv\Scripts\python.exe -m tools signal evaluate --package <package> --dataset <dataset> --asset US2000_N --payout 0.86

# Playbook bundle and matcher
.\.venv\Scripts\python.exe -m tools playbook verify --version v1
.\.venv\Scripts\python.exe -m tools playbook evaluate-matcher --version v1 --write

# Reports and trade autopsy
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools report --run latest --write
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56"
.\.venv\Scripts\python.exe -m tools eval_trade --asset US2000_N --time "2026-12-15 10:56" --candidate
```

`tools report` reads the broker journal path recorded in the run's `run.json` (per account); `--broker-journal` overrides. `eval_trade` renders manual decisions (`probability_band`) and generic model receipts.

---

## Replay

```powershell
.\.venv\Scripts\python.exe runner.py replay demo --input tests\fixtures\us2000_5s_ticks.jsonl --data-root .tmp\paper-replay
```

Replay always forces paper mode and runs the primary lane (`US2000_N`); use `--test` for the test settings copy.

---

## Tests and Documentation

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
.\.venv\Scripts\python.exe tools\check_docs.py
```

The test suite covers accounts/schema 5, manual and trained coexistence, probability-band admission, risk/dynamic caps, signal-only hypothetical settlements, playbook matcher, runner CLI, tools, and execution.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `unknown account` | account not declared in `settings.json` | use `live`, `tournament1`, `tournament2`, `tournament3`, or `demo`; bare `runner.py` lists them |
| `settings.test.json` not found | local sandbox copy missing | copy `settings.json` to `settings.test.json` (gitignored) |
| `promotion_scope` error | trained live account using paper-scope manifest | use `trained_v4_live` for trained live accounts or a live-scope manifest |
| `probability_unknown` / `probability_band` rejection | manual mode with playbook off or no probability estimate | enable playbook `shadow`/`enforce`; check manual calibration |
| `dynamic_stake requires playbook...` | dynamic risk without enabled playbook | enable playbook or use fixed stake |
| `live requires balance_id` | account missing pinned balance | set `accounts.<name>.balance_id` to the exact account id |
| `feed_stalled` | chart closed/quiet feed | open the chart; the runner waits, other lanes continue |
| kill switch present | `data/trade/KILL` or per-account kill file exists | remove it only when ready to trade |
| port already in use / `PortInUse` | another runner owns the account bridge port | check `tools runner status`; stop the old runner with `tools runner stop <account>` or use a free account/port |
| `extension did not connect` | no extension tab is connected to that port (or wrong Chrome profile port) | check the extension Bridge port for that profile, reload the IQ Option tab, verify `tools runner status` |
| ghost runner trading after terminal closed | runner started in background or lost Ctrl+C | check `tools runner status`; use `tools runner stop <account>`; extension popup shows active PID/port/run |
| stale stop marker | old `data/trade/<account>.stop` | runner clears its account marker at startup; global `data/trade/STOP` must be removed explicitly |
| calibration/package error | missing lane tick sizes or manifest | check lane `min_tick_size`/`pip_size` and manifest paths |

---

## Related Documentation

- `AGENTS.md` — source of truth
- `README.md` — setup and overview
- `docs/system/03_CONFIGURATION.md` — schema 5 reference
- `docs/system/23_MANUAL_MODE_AND_DECISION_JOURNAL.md` — manual/journal contracts
- `docs/system/11_RUNTIME_AND_ENTRYPOINT.md` — runtime and commands
- `docs/system/21_SIGNAL_ENGINES.md` — signal engines and playbooks
