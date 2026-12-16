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
- The broker journal recorded in `run.json` (`execution.broker_journal`, per account: `data/trade/{account}-orders.jsonl`); `--broker-journal` overrides. `run.json` also records the account and mode.

## Outputs

- Console: the Markdown report, JSON, or HTML.
- `--write`: `report.json`, `report.md`, `report.html` in the run directory.

## Rules

- A trade with no settlement is unresolved; it is never a win or a loss.
- A draw is a draw for both sides.
- The report reads journals only; it does not replay signal logic.
- Reconciliation issues are surfaced, not hidden; unmatched confirmed orders and open/unsettled live positions are reported.
- `--settings` is not accepted; the tool reads `settings.json` for roots and reporting switches, and needs no account.

See [Logging and Reporting](../../docs/system/22_LOGGING_AND_REPORTING.md).
