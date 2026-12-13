# Components

Status: Current

> Each component owns one job and exchanges plain data. `runner.py` wires them; no component imports another component's internals.

---

## Component Map

| Component | Responsibility | Location |
|---|---|---|
| WebSocket intercept | Wrap the page socket, forward candle frames | `chrome-extension/inject.js` |
| Local forwarder | Validate the sender, forward to the receiver, reconnect and queue | `chrome-extension/content.js` |
| Receiver | Validate the envelope, stamp `received_at`, buffer per `active_id`, call the sink | `components/receiver.py` |
| Asset registry | Resolve `active_id` ↔ name; never guess | `engines/market/assets.py`, `asset_names.json` |
| Asset discovery | Print observed `active_id` identities | `runner.py asset-discover` |
| Tick normalization | Payload → `TickData`; reject bad price, wrong id, missing time | `engines/market/ticks.py` |
| Feed | Bounded async queue between the receiver sink and the consumer | `engines/market/feed.py` |
| Calibration | Load and validate the event calibration overlay | `engines/signal/calibration.py` |
| Package preflight | Resolve and validate the configured event package | `engines/signal/packages.py` |
| Event runtime | Data Engine update, candidate ledger, trigger evaluation, warmup flags | `engines/signal/runtime.py` |
| Execution protocol | Contract shared by paper and future broker adapters | `engines/execution/base.py` |
| Paper execution | Open, hold, and settle one fixed-stake trade | `engines/execution/paper.py` |
| Fixed stake | Fixed-stake policy | `engines/risk/stake.py` |
| Run store | Run metadata and directories | `engines/storage/runs.py` |
| Journals | Signals, trades, ticks as JSONL | `engines/storage/journals.py` |
| Candidate ledger | Candidate wiring to the vendored ledger | `engines/storage/candidates.py` |
| Telemetry | Heartbeat and event lines | `engines/telemetry/status.py` |
| Settings | Typed settings loader and validation | `settings.py` |

Broker history and order placement are not implemented. History is collected by scrolling the chart through `tools history_data harvest`.

---

## Boundaries

1. `runner.py` may import every component; no component imports `runner`.
2. `components/` is upstream of `engines/`. The engine never imports the receiver's internals; it installs a sink.
3. `pocket_core/` is imported, never edited.
4. `tools/history_data` may import `engines/`; it never edits `pocket_core/`.
5. Components exchange dataclasses (`TickData`, `Signal`, `PaperTrade`, `Settlement`), not private state.

---

## The Execution Contract

`ExecutionEngine` is a protocol with `active_trade`, `on_tick`, `on_signal`, and `close`. The paper engine implements it today. A broker adapter will implement the same surface but settle from broker events rather than local ticks, and will add a settlement channel.

---

## Related Documentation

- [System Overview](01_OVERVIEW.md)
- [Interfaces](04_INTERFACES.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [Testing Strategy](05_TESTING.md)

---

*Last updated: 2026-12-12*
