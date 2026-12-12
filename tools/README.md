# Tools

Small, single-purpose tools. Each one is a package with its own `cli.py` and `README.md`, dispatched from a shared hub:

```powershell
python -m tools <command> [args]
```

`runner.py` stays the entry point for the **live lane**. Tools cover everything that is not the live lane: data acquisition, dataset export, and repository maintenance.

---

## Commands

| Command | Package | Purpose |
|---|---|---|
| `history_data` | `tools/history_data/` | Capture and inspect tick data |
| — | `tools/check_docs.py` | Documentation checker (run directly) |
| — | `tools/install_hooks.py` | Install the git hooks (run directly) |
| — | `tools/sync_pocket.py` | Vendored engine sync (run directly) |
| — | `tools/discover_asset.py` | Asset id discovery helper (run directly) |

Flat scripts stay flat, mirroring the donor project's layout. Packages are used when a tool has more than one module.

---

## Adding a tool

1. Create `tools/<name>/` with `__init__.py`, `cli.py`, `README.md`.
2. Expose `main(argv) -> int` in `cli.py`.
3. Register it in `COMMANDS` in `tools/__main__.py`.
4. Add a test in `tests/test_tools_cli.py`.

Rules:

- One tool, one job.
- No tool imports another tool.
- Tools may import `engines/`, `components/`, and `settings`.
- A tool never edits `pocket_core/`.

---

## history_data

```powershell
# Capture live ticks to data/history/{asset}/{date}/part-NNNN.csv
.\.venv\Scripts\python.exe -m tools history_data record

# Rows, span, parts, and asset totals
.\.venv\Scripts\python.exe -m tools history_data status
```

| Flag | Default | Meaning |
|---|---|---|
| `--settings` | `settings.json` | Settings path |
| `--active-id` | from settings | Override the pinned asset id |
| `--flush-rows` | `10000` | Rows per part |
| `--flush-seconds` | `60` | Maximum buffer age before a part is written |
| `--status-seconds` | `15` | Console status interval |

The recorder binds the receiver port, so only one process may own `8765` at a time. `record` evaluates no signals and cannot place a trade.

See [Dataset Store](../docs/data/11_DATASET_STORE.md).

---

## Reverse engineering

Broker history and order placement are not documented. The tool records the browser's own traffic so the API can be written against evidence.

```powershell
# 1. record every frame the page sends and receives
.\.venv\Scripts\python.exe -m tools history_data listen

# 2. in another terminal, label each action before performing it
.\.venv\Scripts\python.exe -m tools history_data mark page_load
.\.venv\Scripts\python.exe -m tools history_data mark scroll_1

# 3. after Ctrl+C, find the history request and build the asset registry
.\.venv\Scripts\python.exe -m tools history_data review --write
.\.venv\Scripts\python.exe -m tools history_data assets --write

# 4. optionally test the ssid directly
.\.venv\Scripts\python.exe -m tools history_data handshake
```

| Command | Purpose |
|---|---|
| `listen` | Serves `ws://127.0.0.1:8766` and appends frames to `data/capture/{session}/frames.jsonl` |
| `mark` | Sends a marker to the listener so one UI action can be isolated |
| `review` | Groups frames by marker, scores outgoing range requests, writes `review.md` |
| `assets` | Finds the instrument catalogue and writes `asset_names.json` (`--write`, `--pin`) |
| `handshake` | Connects directly with `IQ_SSID`, prints the handshake, disconnects |

`listen` uses a **second port** so discovery never disturbs the paper receiver on `8765`.

Captures are evidence, not documentation. They contain account context, live in gitignored `data/capture/`, and are scrubbed before any frame is pinned as a fixture.

### The ssid

`handshake` reads the session token from the `IQ_SSID` environment variable, then from `ssid.env` at the repo root. `ssid.env` is gitignored. The token is never logged, printed in full, or written into a capture fixture.

---

## Broker history

Date-range fetching, modelled on the donor project's tool so the flags are the same.

```powershell
# a lookback window
.\.venv\Scripts\python.exe -m tools history_data fetch --days 30
.\.venv\Scripts\python.exe -m tools history_data fetch --hours 48

# an explicit UTC range
.\.venv\Scripts\python.exe -m tools history_data fetch --start 2026-12-01 --end 2026-12-08

# only weekday daytime, resumable, merged
.\.venv\Scripts\python.exe -m tools history_data fetch --days 30 --weekdays mon-fri --time-window 07:00-18:00 --resume --merge

# show the plan without sending anything
.\.venv\Scripts\python.exe -m tools history_data fetch --days 7 --dry-run

# how far back does the broker actually serve?
.\.venv\Scripts\python.exe -m tools history_data probe --days 1,7,30

# coverage, then post-processing
.\.venv\Scripts\python.exe -m tools history_data status
.\.venv\Scripts\python.exe -m tools history_data merge --start 2026-12-01 --end 2026-12-08
.\.venv\Scripts\python.exe -m tools history_data split --start 2026-12-01 --end 2026-12-08
```

| Flag | Meaning |
|---|---|
| `--start` / `--end` | UTC ISO or epoch; `--end` defaults to now |
| `--hours` / `--days` | look back from now (mutually exclusive) |
| `--weekdays` | `mon-fri`, `sat,sun`, or `0-6` |
| `--time-window` | `07:00-18:00` UTC; wraps past midnight if needed |
| `--page-size`, `--max-pages`, `--pace-seconds`, `--timeout` | pagination and throttling |
| `--chunk-hours` | planning chunk size for `--dry-run` |
| `--resume` | continue from the checkpoint anchor |
| `--merge` | write one merged file for the range |
| `--dry-run` | print the request plan and send nothing |

### Layout

```text
data/history/assets/BTCUSD_otc/
├── 2026-12-12/part-0000.csv                                  # live capture
├── BTCUSD_otc_20261201T000000Z_20261208T000000Z_ticks.csv    # fetched range
├── checkpoint.json                                           # resume + retention
└── sessions/                                                 # per-range manifests + day splits
```

Fetched rows carry `provenance=broker_seed`. Fetched history is context — it does not warm the signal lane and is not the training corpus.

> **Current limitation:** the wire request frame is not discovered yet, so `fetch` and `probe` exit with an explanatory error. `--dry-run` works today. Once `review` identifies the frame, one adapter fills the gap.

---

*Last updated: 2026-12-12*
