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

*Last updated: 2026-12-12*
