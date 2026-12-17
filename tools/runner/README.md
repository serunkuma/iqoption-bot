# runner

Lifecycle helpers for account runners. Read-only `status` lists entries from
`data/trade/active-runners/<port>.json`. `stop <account>` writes
`data/trade/<account>.stop`; the runner heartbeat consumes it and performs the
normal graceful shutdown (settlement wait, final status/report, port close).
`stop --all` writes the global `data/trade/STOP` marker. `KILL` remains the
order-blocking kill switch.

```powershell
.\.venv\Scripts\python.exe -m tools runner status
.\.venv\Scripts\python.exe -m tools runner status --json
.\.venv\Scripts\python.exe -m tools runner stop tournament2
```
