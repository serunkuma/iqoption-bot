# Runtime and Entry Point

Status: Current

> `runner.py` is the only entry point. It owns process lifecycle and wiring; the receiver, engines, and storage stay independently testable.

---

## Commands

`runner.py` is the live-lane entry point. Data acquisition runs through `tools`.

| Command | Purpose | Writes |
|---|---|---|
| `runner.py paper` | Start the receiver, event runtime, and paper execution (on hold) | `data/runs/{run_id}/`, ledger, chain memory |
| `runner.py check` | Validate settings, calibration, and the event package | nothing |
| `runner.py asset-discover` | Print observed `active_id` identities | nothing |
| `runner.py replay` | Feed a JSONL tick fixture through the paper runtime | isolated `--data-root` |
| `tools history_data harvest` | Collect broker history by scrolling | `data/history/assets/` |
| `tools history_data status` | Summarise stored candles and derived ticks | nothing |

Global flags:

| Flag | Default | Meaning |
|---|---|---|
| `--settings` | `settings.json` | Settings path |
| `--log-level` | `INFO` | Log level |

```powershell
.\.venv\Scripts\python.exe runner.py check
.\.venv\Scripts\python.exe runner.py asset-discover --seconds 30
.\.venv\Scripts\python.exe runner.py replay --input tests\fixtures\btcusd_ticks.jsonl --data-root .tmp\paper-replay
.\.venv\Scripts\python.exe runner.py paper
```

---

## `paper`

| Flag | Default | Meaning |
|---|---|---|
| `--settings` | `settings.json` | Settings path |
| `--no-tick-journal` | off | Skip the per-tick journal |

Startup order:

1. Validate settings and calibration; resolve the event package.
2. Create the run directory, journals, candidate ledger, and runtime.
3. Install the feed sink and start `receiver.serve`.
4. Start the heartbeat loop and the consumer loop.
5. On shutdown: settle nothing artificially, mark an open trade `unresolved`, archive the vendor session, finalise `run.json`.

The lane refuses to start if settings or the package are invalid. It never places a broker order.

---

## `check`

```text
paper check ok: asset=BTCUSD_otc active_id=<id> min_tick=... pip=... package=<version> scope=paper
```

Exit `2` means a settings, calibration, or package error. Use it as the pre-flight before `paper`.

---

## `asset-discover`

Binds the receiver, listens for `--seconds`, and prints per `active_id`:

```text
active_id=... count=... identity={...}
```

It binds the same port as `paper`, so never run both at once. Copy the id into `settings.json`.

---

## `replay`

| Flag | Default | Meaning |
|---|---|---|
| `--input` | required | JSONL tick fixture |
| `--data-root` | required | Isolated data root |
| `--settings` | `settings.json` | Settings path |

Replay remaps every storage root under `--data-root`, so a replay cannot pollute a live run. It prints ticks, signals, trades, settlements, unresolved count, and the archive path.

Replay is a validation tool. It is not a production warmup path.

---

## Wire Rules

1. `runner.py` may import every component; no component imports `runner`.
2. `components/` is upstream of `engines/`; the engine installs a sink.
3. `pocket_core/` is imported, never edited.
4. Components exchange dataclasses, never private state.
5. Every write goes under `settings.storage` or the replay `--data-root`.
6. A failure in one task cancels the others and finalises the run.

---

## Planned Commands

| Command | Purpose | Milestone |
|---|---|---|
| `history` | Fetch broker candles/ticks into the dataset | A4 |
| `dataset` | Report or export the dataset store | B1/B2 |

`tools/check_docs.py` remains the documentation entry point and is also invocable as a module.

---

## Related Documentation

- [Components](02_COMPONENTS.md)
- [Configuration](03_CONFIGURATION.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [Interfaces](04_INTERFACES.md)

---

*Last updated: 2026-12-12*
