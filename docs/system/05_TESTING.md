# Testing Strategy

Status: Current

> The suite covers the paper lane, the CSV history store, and the tools hub. `unittest discover` runs green with no network access.

---

## Running

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```

No test touches the network, a browser, or an account.

---

## Modules

| Module | Covers |
|---|---|
| `test_docs.py` | Status labels, link resolution, index reachability, stale-reference lint |
| `test_hooks.py` | Hook installer behaviour |
| `test_settings.py` | Settings parsing, validation, failure modes |
| `test_ticks.py` | Bridge frame parsing, per-asset subscriptions, stale guard |
| `test_tick_normalization.py` | Price/time/id rejection reasons, `TickData` mapping |
| `test_feed.py` | Bounded queue, drop accounting, rejection counters |
| `test_event_runtime.py` | Event warmup flags, calibration wiring, candidate ledger |
| `test_cycle_driven.py` | Cycle calibration, streak, cycle shape, C8 and bar triggers |
| `test_cycle_dataset.py` | Bars-only samples, one-minute grid, flat-is-a-loss |
| `test_signal_lane.py` | Engine selection, payout-floor refusal, manual/rule modes |
| `test_signal_runtime_cycle.py` | Cycle lane end to end through `SignalRuntime` |
| `test_execution_blitz.py` | Demo order placement, guard refusals, adoption, shutdown wait |
| `test_full_flow.py` | Ticks to signal to demo order to broker settlement |
| `test_runner_demo.py` | Runner-level demo lane: order, settlement, counters, report |
| `test_report.py` | Summary, rendering, and broker reconciliation issues |
| `test_paper_execution.py` | Open/hold/settle, draw handling, late estimates, unresolved |
| `test_storage.py` | Run store, journals, candidate ledger paths |
| `test_dataset.py` | CSV parts, header, rotation, atomic rename, dedupe, status, manifest |
| `test_tick_store.py` | Canonical live tick corpus: schema, dedupe, status, event replay read |
| `test_bars.py` | 5s bar aggregation, ohlc4 offsets, offline/live grid parity |
| `test_runner_bar_grid.py` | Runner aggregates raw ticks into 5s observations before the engine |
| `test_live_ledger.py` | Persistent UTC-day live settlement ledger |
| `test_packages.py` | Paper/live package scope enforcement |
| `test_shutdown.py` | Stop event, final status/summary, feed watchdog, settlement drain |
| `test_event_dataset.py` | Event samples built from a live tick file |
| `test_event_calibration.py` | Chain removal, 0.86 payout floor, asset tick-size lookup |
| `test_event_decision.py` | Weighted decision engine: level floors, rotation direction, no chain fields |
| `test_event_package.py` | Package serving, filter veto, dead band |
| `test_architecture.py` | Package import boundaries and runner-only wiring |
| `test_tools_cli.py` | Hub dispatch, usage, unknown command, `history_data status`, active-id resolution |

Helpers: `paper_helpers.py` builds settings and trades for the paper tests.

Historical modules that described the removed `engine/` package were deleted on 2026-12-12; `unittest discover` no longer reports import errors.

---

## What Is Not Covered

- No integration test against a live broker socket.
- No fixture-driven test of the history protocol (arrives with the probe).
- No test of broker order placement (arrives with the demo path, against a fake transport).
- No long-running soak test of the bridge or the recorder.

---

## Testing Rules

1. Tests never touch the network or an account.
2. The broker API is tested through `FakeTransport`, never a real socket.
3. Wire frames are pinned fixtures; a protocol test loads a fixture, not a literal from memory.
4. Time is injected; no `sleep` in unit tests.
5. A settlement test states entry, exit, direction, and outcome.
6. A storage test writes to a temporary directory and reads its own output back.

---

## Documentation Checks

```powershell
.\.venv\Scripts\python.exe tools\check_docs.py
```

Enforces:

1. Every markdown file under `docs/` carries a status label.
2. Every relative link resolves.
3. Every doc is reachable from `docs/index.md`.
4. A `Current` doc does not reference removed modules, removed commands, the orphaned TOML configuration, or the removed feature-stack names.

Rule 4 exists because the previous doc set claimed `Current` while describing deleted code.

---

## Related Documentation

- [Components](02_COMPONENTS.md)
- [Runtime and Entry Point](11_RUNTIME_AND_ENTRYPOINT.md)
- [Limitations and Backlog](10_LIMITATIONS_AND_BACKLOG.md)

---

*Last updated: 2026-12-12*
