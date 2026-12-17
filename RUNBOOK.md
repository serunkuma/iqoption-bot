# RUNBOOK: Operating IQ Option Bot

Status: Current

> Five accounts, one document. `runner.py demo|live|tournament1|tournament2|tournament3` trades the selected pinned account; all accounts currently use the `manual` signal set. `--paper` settles locally with the account's risk; `--signal-only` journals signals/risk without orders; `--test` swaps to the local untracked `settings.test.json` sandbox.

---

## Core Rules

1. **Documentation is authority.** Read `AGENTS.md` before changing or operating the system.
2. **The account is the environment.** `settings.json` schema 5 declares seven global lanes (four trading/manual lanes plus three collect-only lanes), named signal sets, and the `live`, `tournament1`, `tournament2`, `tournament3`, and `demo` accounts. There is no `--settings` flag and no live confirmation flag; a live account command sends real orders.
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
| `tournament2` (TOURNAMENT IQ LAUNCH) | live | `8768` | `manual` | account-level martingale $3/$7/$15/$33 (max 4, reset bust) | 4 (1 per asset) | `data/trade/tournament2-orders.jsonl`, `data/trade/tournament2-ledger/` |
| `tournament3` (TOURNAMENT WEEKEND TREAT) | live | `8769` | `manual` | fixed $1 | 4 (1 per asset) | `data/trade/tournament3-orders.jsonl`, `data/trade/tournament3-ledger/` |

All accounts trade the same three trading lanes: `US2000_N`, `XAUUSD_op`, `USOUSD_op` (schedules UTC+03:00, 60s pre-close buffer). Three additional **collect-only** lanes, `US30_N` (active_id `1472`, broker `US30:N`), `US100_N` (active_id `1471`, broker `USNDAQ100:N`), and `DXY` (active_id `2325`, broker `DXY`), use the same schedule and write live ticks to `data/ticks/{asset}/{UTC-day}.csv` (`provenance=live`) but require no profile and place no orders. DXY is collected but remains untraded because no feasible manual profile exists. Each configured asset needs its own open chart in the matching Chrome profile. Ticks, candidates, and decision journals are shared by asset; order journals and day ledgers are per account.

All accounts use the `manual` signal set with pinned `XAUUSD_op`, `US2000_N`, and `USOUSD_op` aggressive profiles (`config/manual/{asset}/aggressive.json`). Manual mode is hard-gated by the profile probability bands and requires `playbook.enabled` with `shadow` or `enforce` (currently `shadow`). Dynamic stake requires an enabled playbook and amplifies only on matcher-pass `allow` conditions in bands above `edge_low_*`; cautious conditions stay at base stake.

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

# Bare runner lists known accounts and exits non-zero
.\.venv\Scripts\python.exe runner.py
```

`--paper` and `--signal-only` are mutually exclusive parameters on the account command. Normal trading is the default when neither is passed. Ctrl+C waits for the broker settlement of every open lane, bounded by the contract plus `execution.shutdown_settle_seconds`; a second Ctrl+C forces exit. A global kill switch (`data/trade/KILL`) and optional per-account kill file stop broker starts.

### Runner lifecycle, ports, and graceful stop

- Only one runner can own an account's bridge port. A second start fails immediately with a clear port-in-use error; it no longer waits 60 seconds and reports a misleading extension connection failure.
- Active runners register under `data/trade/active-runners/<port>.json` with `account`, `pid`, `port`, `run_id`, `mode`, `status`, and heartbeat age; the entry is removed on graceful exit.
- `tools runner status` lists registered runners; `tools runner stop <account>` writes `data/trade/<account>.stop`, which the runner heartbeat consumes and performs normal graceful shutdown (settle open trades, write final status/report, close the bridge port). `tools runner stop --all` writes the global `data/trade/STOP` marker.
- `KILL` blocks new orders; `STOP`/`<account>.stop` stop the runner process cleanly. The extension popup also has a **Stop runner** button and displays the active runner identity (`pid`, `port`, `run_id`, account, signal set, stake mode, heartbeat age).
- Collection is shared across accounts through a single-writer lease at `data/trade/collector.lock`. Only the lease leader appends to `data/ticks`; other active runners remain collection standby and take over automatically if the leader releases or its heartbeat goes stale (>20s). The popup **Data collection** card shows leader/standby state and each collector lane's status, ticks, written rows, and last-tick age.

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

Martingale is opt-in per account (`accounts.<name>.martingale`, 86% floor, `amounts.level_1 == stake`, contiguous increasing ladder, `max_level`, `on_bust=reset|halt`, `halt_scope=lane|account`, `scope=lane|account`); fixed stake is the default. `scope: account` shares one ladder across all trading lanes in the account; `scope: lane` keeps one per asset. The three `edge_low_*` probability bands are fixed only; dynamic stake amplification applies at `edge_moderate_1` (cap 1.25), `edge_moderate_2` (cap 1.5), `edge_high_1` (cap 1.75), and `edge_high_2` (cap 2.0). Fixed/martingale/dynamic are mutually exclusive and the base stake is the floor. Dynamic stake requires `playbook.enabled` with `shadow` or `enforce` and never exceeds available balance.

```powershell
# Calculate a ladder without writing files
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1 --max-level 5 --balance 8.06

# Configure an account in settings.json (backup + atomic validate/write)
.\.venv\Scripts\python.exe -m tools martingale set tournament2 --stake 5 --enable --dry-run
.\.venv\Scripts\python.exe -m tools martingale show tournament2
.\.venv\Scripts\python.exe -m tools martingale reset tournament2 --asset US2000_N
```

Persisted ladder state lives in `data/trade/martingale-state.json`; keys include mode/account (`scope: account` uses the shared `ACCOUNT` key, `scope: lane` uses the asset). A draw keeps the level and loss streak. With `on_bust=reset` the ladder resets to level 1; `halt` stops the lane (`halt_scope=lane`) or account (`halt_scope=account`).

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

Manual mode is hard-gated by the active 8-band table: `below_breakeven` or unknown probability is denied; `edge_low_*` is fixed-only. Manual probability is the v2 scorecard table lookup. Manual accounts therefore need the playbook matcher enabled (`shadow` or `enforce`); `playbook.mode: off` denies every manual candidate. Trained mode keeps its package filter threshold as the primary gate; the band is still journaled (`probability_band`) and caps dynamic stake. Existing trained risk profiles are untouched and consume the global 8-band fallback until new ones pin their own thresholds. Shadow playbook mode is order-neutral; only `enforce` uses scorecard ranking/conflict gates. The old 5-point probability bucket is gone; journals carry `probability_band`, the full playbook/scorecard reproduction trail, and 60s labels.

Walk/replay/compare manual decisions (no account):

```powershell
.\.venv\Scripts\python.exe -m tools manual journal --run latest --format md
.\.venv\Scripts\python.exe -m tools manual walk --run latest --asset US2000_N --reveal
.\.venv\Scripts\python.exe -m tools manual compare --run latest --model v4 --threshold 0.5376
.\.venv\Scripts\python.exe -m tools manual replay --run latest --asset US2000_N --write
.\.venv\Scripts\python.exe -m tools manual backtest --run latest --asset US2000_N --stake-mode fixed
.\.venv\Scripts\python.exe -m tools manual dataset --run latest --output data\event_datasets\manual\latest.jsonl
```

Replay writes the standard `DecisionJournal` schema under `data/decisions/replay/{run_id}`; journal/compare/backtest/dataset merge replay rows with the run's auto rows.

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
