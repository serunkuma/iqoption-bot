# Logging and Reporting

Status: Current

> Console telemetry is for the operator. The run journals and report are the
> audit trail. A report never invents an outcome and never re-simulates a trade.

---

## Files per Run

```text
data/runs/{run_id}/
├── run.json          # metadata, lanes, execution config, counters, report paths
├── status.json       # latest heartbeat, with a per-lane block
├── events.jsonl      # lifecycle events, one object per line
├── signals.jsonl     # every admitted signal, with its asset
├── trades.jsonl      # open / settlement / unresolved rows, with their asset
├── ticks.jsonl       # per-tick journal (optional)
├── report.json       # generated summary, per-asset breakdown, and reconciliation
├── report.md         # human-readable report
├── report.html       # self-contained static report
└── run.log           # full Python log for the run
```

One run covers every lane, so the journals are shared and every row names its
`asset`. `run.json` carries a `lanes` array (one entry per asset with its signal,
calibration, package, counters, grid, readiness, and failure state) plus
`failed_lanes`.

Broker orders keep their own durable journal at `data/trade/orders.jsonl`
(written by `IQClient`: `intent`, `confirmed`, `rejected`, `settlement`). The
report reconciles the run against it.

---

## Events

`events.jsonl` records discrete lifecycle facts, not heartbeats:

| Kind | When |
|---|---|
| `broker_ready` | demo lane has a balance and a payout quote |
| `position_adopted` | an open broker position was adopted on startup |
| `order_intent` | a signal passed the guard and is about to be sent |
| `order_confirmed` | the broker returned the option frame |
| `order_rejected` | a typed refusal (rate, cap, kill switch, broker) |
| `order_unconfirmed` | timeout or lost connection; lane halts |
| `order_skipped` | a guard reason (open trade, account exposure, expiry, payout floor, cooldown) |
| `settlement` | a trade resolved (paper or broker) |
| `halt` | the guard stopped new orders, for every lane |
| `halt_cleared` | startup `start_run` cleared a stale previous-run coordinator halt |
| `lane_failed` | one lane's feed or runtime raised; the other lanes keep running |
| `run_error` | startup failure |

The same rows are printed as compact `[KIND] key=value` lines on the console.

---

## Console

- One `[STATUS]` line per `telemetry.heartbeat_seconds`, with a per-lane block.
- Discrete `[SIGNAL]`, `[ORDER_INTENT]`, `[ORDER_CONFIRMED]`, `[SETTLEMENT]`,
  `[HALT]`, `[LANE_FAILED]`, `[RUN_ERROR]` lines.
- A `[START]` line naming every lane, and one `[LANE]` line per lane at startup.
- A loud `[MODE] demo` / `[MODE] LIVE` banner when broker orders will be sent.

The full stream goes to `run.log` at `INFO`.

---

## Report

`tools report` reads the journals and renders a report:

```powershell
.\.venv\Scripts\python.exe -m tools report --run latest
.\.venv\Scripts\python.exe -m tools report --run latest --json
.\.venv\Scripts\python.exe -m tools report --run latest --write
.\.venv\Scripts\python.exe -m tools report --list
```

Metrics:

| Group | Fields |
|---|---|
| Signals and orders | signals, intent, confirmed, rejected, unconfirmed |
| Results | trades, resolved, unresolved, wins, losses, draws, unknown |
| Quality | win rate, net, EV per trade, EV as a share of staked amount |
| Execution | average payout, average stake, fill delay, hold time |
| Breakdowns | per UTC hour, per UTC day |
| Candidates | ledger total, admitted, rejected, reasons, feature schema |
| Reconciliation | confirmed/settlement entries and typed issues |

Reconciliation issue kinds: `missing_option_id`, `missing_confirmation`,
`missing_settlement`, `outcome_mismatch`, `profit_mismatch`.

The runner writes `report.json`, `report.md`, and `report.html` at the end of
every run when `reporting.enabled` is true. `tools report --write` regenerates
them.

---

## Rules

1. A trade with no settlement stays unresolved; it is never a win or a loss.
2. A draw is a draw for both sides; it is not a PUT win.
3. The report reads journals only; it does not replay signal logic.
4. The broker journal is the reconciliation source, not the run journal.
5. A clean report is not evidence of an edge.

---

## Related Documentation

- [Execution and Resolution](14_EXECUTION_AND_RESOLUTION.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [IQ Option API](19_IQ_OPTION_API.md)
- [Model Validation](09_MODEL_VALIDATION.md)

---

*Last updated: 2026-12-14*
