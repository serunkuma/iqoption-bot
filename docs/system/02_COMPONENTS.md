# Components

Status: Current

> Each component owns one job and exchanges plain data. `runner.py` wires them; no component imports another component's internals.

---

## Component Map

| Component | Responsibility | Location |
|---|---|---|
| WebSocket intercept | Wrap the page socket, forward every frame in both directions | `chrome-extension/inject.js` |
| Local forwarder | Validate the sender, forward to the bridge, reconnect and queue | `chrome-extension/content.js` |
| Bridge | One local socket: receive frames from every open tab, send a frame to one client, remember recent frames, fan out to sinks | `iqoption_api/transport.py` |
| Tick subscriptions | Filter the shared stream per asset, stamp `received_at`, queue ticks | `iqoption_api/ticks.py` |
| Asset registry | Resolve `active_id` ↔ name; never guess | `engines/market/assets.py`, `asset_names.json` |
| Asset discovery | Print observed `active_id` identities | `runner.py asset-discover` |
| Tick normalization | Payload → `TickData`; reject bad price, wrong id, missing time | `engines/market/ticks.py` |
| Observation grid | Aggregate raw ticks into clock-aligned bars and emit one close observation per bar | `engines/data/bars.py` |
| Feed | Subscribe for one lane's asset, normalize events, count rejections | `engines/market/feed.py` |
| Calibration | Load and validate the event calibration overlay | `engines/signal/calibration.py` |
| Package preflight | Resolve and validate each lane's event package | `engines/signal/packages.py` |
| Event runtime | Data Engine update, candidate ledger, trigger evaluation, warmup flags | `engines/signal/runtime.py` |
| Execution protocol | Async contract shared by paper and demo-broker adapters | `engines/execution/base.py` |
| Paper execution | Open, hold, and settle one fixed-stake trade locally | `engines/execution/paper.py` |
| Demo execution | Place one Blitz order, confirm, and settle from the broker | `engines/execution/blitz.py` |
| Portfolio | Shared guard, per-asset and account exposure counts, live day ledger | `engines/execution/portfolio.py` |
| Execution guard | Payout floor, open-trade refusal, kill switch, cooldown, halt | `engines/execution/guard.py` |
| Fixed stake | Fixed-stake policy | `engines/risk/stake.py` |
| Run store | Run metadata and directories | `engines/storage/runs.py` |
| Journals | Events, signals, trades, ticks as JSONL | `engines/storage/journals.py` |
| Candidate ledger | Candidate wiring to the candidate ledger | `engines/storage/candidates.py` |
| Live tick corpus | Append normalized ticks per asset per UTC day | `engines/storage/ticks.py` |
| Broker history reader | Warm-up candles from the stored broker corpus | `engines/storage/history_csv.py` |
| Run session | Identity, payload, journals, and report finalisation shared by every lane | `engines/runtime/session.py` |
| Payout log | Quoted payout history per run | `engines/execution/payout_log.py` |
| Telemetry | Heartbeat, event lines, run log | `engines/telemetry/` |
| Reporting | Run summary, breakdowns, broker reconciliation | `engines/reporting/` |
| Settings | Typed settings loader and validation | `settings.py` |

History and demo order placement are implemented. Real-money placement is not.

---

## Boundaries

1. `runner.py` may import every component; no component imports `runner`.
2. `iqoption_api/` owns the broker boundary: the bridge, the frame shapes, and tick subscriptions. `engines/` consumes subscriptions and never reaches into the socket.
3. Broker protocol shapes live in `iqoption_api/protocol.py` and are only added from a capture.
4. `tools/history_data` uses the same bridge; it never opens a second socket.
5. Components exchange dataclasses (`TickData`, `Signal`, `PaperTrade`, `Settlement`), not private state.

---

## The Execution Contract

`ExecutionEngine` is an async protocol with `start`, `active_trade`, `on_tick`,
`on_signal`, and `close`. `PaperExecutionEngine` settles from local ticks;
`BlitzExecutionEngine` places one order through `IQClient`, confirms from the
`option` frame, and settles from the broker's `position-changed`. Both write the
same `TradeRecord` row and are selected by the account kind and runtime modifier (`--paper`, `--signal-only`, normal).

---

## Related Documentation

- [System Overview](01_OVERVIEW.md)
- [Interfaces](04_INTERFACES.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [Testing Strategy](05_TESTING.md)

---

*Last updated: 2026-12-14*
