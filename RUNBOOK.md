# RUNBOOK: Operating IQ Option Bot

Status: Current

> The only runnable lane is **paper**. It never places a broker order. Commands below the paper lane describe the next build targets and are marked planned.

---

## Core Rules

1. **Documentation is authority.** Read `AGENTS.md` before changing or operating the system.
2. **Do not trade real money.** There is no broker adapter, complete risk manager, or kill switch.
3. **Check the status label.** Only follow docs marked `Status: Current`.
4. **Use the virtual environment.** Never run bare `python`.
5. **Keep this runbook current** when commands or behaviour change.
6. **Treat captured data as sensitive.** Do not publish raw account or session data.

---

## Data Collection (Active)

Paper trading is on hold until an IQ-trained artifact exists, so tick capture has its own tool.

### 1. Pin the asset id

```powershell
.\.venv\Scripts\python.exe runner.py asset-discover
```

Copy the printed `active_id` into `settings.json` as `asset.active_id`. Do not run this at the same time as the recorder; both bind port `8765`.

### 2. Capture ticks

```powershell
.\.venv\Scripts\python.exe -m tools history_data record
```

Expected log lines:

```text
[START] capture run=... asset=BTCUSD_otc active_id=... root=...\data\history receiver=127.0.0.1:8765
Waiting for the extension on ws://127.0.0.1:8765 (Ctrl+C to stop)
[CAPTURE] frames=... accepted=... buffered=... parts=... rows=...
```

With the extension loaded and an IQ Option page open, `accepted` should climb in step with the platform's ticks.

Parts land at `data/history/BTCUSD_otc/2026-12-12/part-0000.csv`. A part is written every `--flush-rows` rows (default 10 000) or `--flush-seconds` seconds (default 60).

### 3. Check what was captured

```powershell
.\.venv\Scripts\python.exe -m tools history_data status
```

```text
history root : ...\data\history
parts      : 4
rows       : 38120
span_hours : 6.41
asset      : BTCUSD_otc rows=38120
```

### 4. Stop

Press `Ctrl+C`. The open buffer is flushed before exit; a partial part is never left behind.

Captured ticks cannot be backfilled, so treat every missed session as lost training data.

---

## Paper Lane (On Hold)

> **On hold.** Paper trading is parked until an IQ-trained artifact exists. The lane still runs; it is simply not the active workstream.

### 1. Pre-flight

- [ ] PowerShell open in the repository root.
- [ ] Virtual environment exists and dependencies are installed.
- [ ] Git hooks installed.
- [ ] Extension loaded in Chrome.

```powershell
Test-Path .\.venv\Scripts\python.exe
.\.venv\Scripts\python.exe --version
.\.venv\Scripts\python.exe -m pip show websockets lightgbm
.\.venv\Scripts\python.exe tools\install_hooks.py --status
```

### 2. Discover the asset

Do not run this alongside the paper receiver; both bind the same port.

```powershell
.\.venv\Scripts\python.exe runner.py asset-discover
```

This prints each observed `active_id` with a count and whatever identity fields the payload carried. Copy the `active_id` for your instrument into `settings.json` as `asset.active_id`, and set `execution.payout` to the payout you intend to model.

`asset_names.json` is a hand-maintained `active_id` → display-name map. It ships empty; populate it once you have discovered the ids.

### 3. Validate

```powershell
.\.venv\Scripts\python.exe runner.py check
```

Expected output:

```text
paper check ok: asset=BTCUSD_otc active_id=<id> min_tick=... pip=... package=<version> scope=paper
```

A failure here means settings, calibration, or the event package is wrong. Fix it before starting the lane. Exit code `2` is a settings or calibration error.

### 4. Start the paper lane

```powershell
.\.venv\Scripts\python.exe runner.py paper
```

Expected log lines:

```text
[START] run=<run_id> asset=BTCUSD_otc package=... calibration=...
Listening for tick data on ws://127.0.0.1:8765
Extension connected.
```

Then open or reload the IQ Option Traderoom with the extension enabled.

### 5. Verify ticks

Watch for lines containing `asset=... active_id=... close=...`. If the prices match the platform, capture is working.

If nothing arrives:

| Symptom | Check |
|---|---|
| No `Extension connected.` | Extension enabled? IQ Option page loaded? |
| Connected but no ticks | Correct `active_id`? Is the asset actually ticking? |
| `rejected_other_active_id` in feed stats | `asset.active_id` does not match the payload |

### 6. Confirm readiness

The heartbeat reports warmup state. The lane is not ready until:

| Field | Meaning |
|---|---|
| `snapshot_ready` | The Data Engine has a market snapshot |
| `tick_profiles_ready` | Seven live tick-profile candles exist |
| `market_ready` | The vendor engine will evaluate signals |

Warmup is **live only**. Do not replay historical ticks to fake readiness.

### 7. Read the journals

```text
data/runs/{run_id}/run.json        run metadata, counters, readiness, archive path
data/runs/{run_id}/status.json     latest heartbeat
data/runs/{run_id}/signals.jsonl   one line per candidate signal
data/runs/{run_id}/trades.jsonl    open and settlement events
data/runs/{run_id}/ticks.jsonl     per-tick journal (disable with --no-tick-journal)
```

Run-scoped tick journals are **not** a training dataset. A dedicated dataset store is the next build target.

### 8. Stop

Press `Ctrl+C`.

On shutdown:

- Any open paper trade is written as `unresolved`; no outcome is invented.
- The vendor session archive is written under the package `sessions/` directory.
- `run.json` is finalised with counters and readiness.

A trade still open at shutdown is expected behaviour, not an error.

### 9. Deterministic replay

No browser, no receiver:

```powershell
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\btcusd_ticks.jsonl --data-root .tmp\paper-replay
```

Replay writes to an isolated data root so it cannot pollute a live run. Use it to verify a code change without waiting for the market.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `settings error` at startup | Invalid JSON, unknown key, or `mode` not `paper` | Fix `settings.json`; see [Configuration](docs/system/03_CONFIGURATION.md) |
| `trained package manifest is missing` | The configured calibration points at a missing package | Restore the artifact or switch calibration mode |
| `paper execution requires execution.payout` | `execution.payout` is `null` | Set the payout |
| `active_id_not_configured` | `asset.active_id` is `null` | Run `asset-discover` and pin it |
| Port already in use | Another receiver or `asset-discover` is running | Stop it first |
| No signals for a long time | Warmup incomplete, or thresholds are strict | Check heartbeat readiness fields |
| Paper trade never settles | No ticks after expiry | Check the feed; a late tick is marked `late_estimate` |

---

## Planned: IQ Option API

Not runnable yet. Documented in [IQ Option API](docs/system/19_IQ_OPTION_API.md).

```powershell
# Planned
.\.venv\Scripts\python.exe runner.py history --asset BTCUSD_otc --size 60 --count 500
.\.venv\Scripts\python.exe runner.py dataset --status
```

Sequence when it lands:

1. Probe broker history and pin the confirmed frame shapes as fixtures.
2. Backfill reference candles into the dataset store with `broker_seed` provenance.
3. Keep collecting live ticks; they are the training corpus and cannot be backfilled.
4. Train an IQ artifact; promote paper → demo only after the parity report.

---

## Tests and Documentation

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
.\.venv\Scripts\python.exe tools\check_docs.py
```

`check_docs.py` enforces status labels, link resolution, index reachability, and rejects stale references in `Status: Current` docs. It must exit `0`.

---

## Related Documentation

- [Paper Runtime and Engines](docs/system/18_PAPER_RUNTIME_AND_ENGINES.md)
- [Configuration](docs/system/03_CONFIGURATION.md)
- [Runtime and Entry Point](docs/system/11_RUNTIME_AND_ENTRYPOINT.md)
- [Limitations and Backlog](docs/system/10_LIMITATIONS_AND_BACKLOG.md)
- [Agent Guide](AGENTS.md)

---

*Last updated: 2026-12-12*
