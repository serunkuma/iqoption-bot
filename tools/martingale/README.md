# martingale

Calculate and configure the payout-aware martingale stake ladder. The default
payout floor is **86%** (`0.86`) and martingale is **disabled** until written
with `--enable`.

```powershell
# Calculate a 3-level ladder at the default 86% payout floor
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1

# Up to 5 levels or more
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1 --max-level 5

# Check full exposure against a balance / bust budget
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1 --balance 8.06 --busts 10

# Optional cent-precision ladder (fractional stakes need demo verification)
.\.venv\Scripts\python.exe -m tools martingale calc --stake 1 --rounding cent

# Write the account ladder into settings.json; enable or disable explicitly
.\.venv\Scripts\python.exe -m tools martingale set live1 --stake 1 --enable
.\.venv\Scripts\python.exe -m tools martingale set live1 --stake 1 --on-bust halt --halt-scope lane
.\.venv\Scripts\python.exe -m tools martingale set live1 --disable
.\.venv\Scripts\python.exe -m tools martingale set live1 --stake 1 --max-level 5 --enable --dry-run

# Inspect configuration and persisted per-asset/account loss streak
.\.venv\Scripts\python.exe -m tools martingale show live1

# Clear persisted state
.\.venv\Scripts\python.exe -m tools martingale reset live1 --asset US2000_N
```

## Ladder math

At payout `p` and base stake `L1`:

```text
profit_target = L1 * p
L_n = ceil((sum(L1 .. L_{n-1}) + profit_target) / p)
```

At 86% with whole-dollar rounding, base $1: `1 → 3 → 6 → 13 → 28` (levels 1–5).
The payout floor is conservative: if the actual quote is higher, the ladder
only over-recovers.

## Runtime behavior

- The account ladder lives under `accounts.<name>.martingale`; `enabled: false` keeps fixed stake.
- Enabled uses one ladder with `max_level` levels; `accounts.<name>.stake` is level 1.
- `scope` defaults to `lane` (one streak per asset). `scope: account` shares one persisted ladder across every trading lane in the account; the state key is `{mode}:{account}:ACCOUNT`. A single shared policy object is used by all lanes in a run, so one lane's loss advances the account level and any lane's win resets it.
- A **win** resets to level 1.
- A **draw stays on the same level** and keeps the loss streak.
- A loss advances one level.
- A loss at `max_level` applies `on_bust`:
  - `reset` (default): reset this asset lane to level 1 and continue trading;
  - `halt` with `halt_scope: "lane"` (default scope): halt only this asset lane
    (`martingale_bust_halted`); other lanes keep trading;
  - `halt` with `halt_scope: "account"`: halt through the shared guard so every
    lane stops.
- State persists in `data/trade/martingale-state.json` (the key includes mode/account; `scope: account` uses the shared `ACCOUNT` key instead of the asset symbol).
  A persisted lane halt also survives restarts; `tools martingale reset <account> --asset ...`
  clears both the streak and the lane halt. If a persisted level exceeds a
  lowered `max_level`, startup fails closed and tells the operator to run
  `tools martingale reset`.
- `set --scope account` selects account-wide tracking and disables an enabled
  `dynamic_stake` block when martingale is enabled. `set` validates payout against
  the configured floor, backs up the settings file under `data/backups/settings/`,
  and writes atomically.
- Data files are local/gitignored; no broker connection is made by this tool.
