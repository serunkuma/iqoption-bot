# tools report

Render a run from its journals and reconcile it with the durable broker order
journal.

Status: Current

```powershell
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools report --run latest --json
.\.venv\Scripts\python.exe -m tools report --run latest --write
.\.venv\Scripts\python.exe -m tools report --list
```

## Inputs

- `data/runs/{run_id}/run.json`
- `data/runs/{run_id}/events.jsonl`
- `data/runs/{run_id}/signals.jsonl`
- `data/runs/{run_id}/trades.jsonl`
- `data/trade/orders.jsonl` (broker confirmation and settlement)

## Outputs

- Console: the Markdown report, JSON, or HTML.
- `--write`: `report.json`, `report.md`, `report.html` in the run directory.

## Rules

- A trade with no settlement is unresolved; it is never a win or a loss.
- A draw is a draw for both sides.
- The report reads journals only; it does not replay signal logic.
- Reconciliation issues are surfaced, not hidden.

See [Logging and Reporting](../../docs/system/22_LOGGING_AND_REPORTING.md).
