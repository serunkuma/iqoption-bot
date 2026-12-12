# Testing Strategy

Status: Current

> The runnable suite covers the paper lane. Part of `tests/` still targets the removed `engine/` package and fails at import; those modules are scheduled for deletion with the A0 cleanup.

---

## Current State

`unittest discover` currently reports **import errors**, because 16 modules still import the removed `engine.*` package. Until A0 removes them, run the live subset explicitly:

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_docs tests.test_hooks tests.test_settings tests.test_receiver tests.test_tick_normalization tests.test_feed tests.test_event_runtime tests.test_paper_execution tests.test_storage tests.test_sync_pocket -v
```

---

## Runnable Modules

| Module | Covers |
|---|---|
| `test_docs.py` | Status labels, link resolution, index reachability, stale-reference lint |
| `test_hooks.py` | Hook installer behaviour |
| `test_settings.py` | Settings parsing, validation, failure modes |
| `test_receiver.py` | Envelope validation, `received_at` stamping, buffering, sink dispatch |
| `test_tick_normalization.py` | Price/time/id rejection reasons, `TickData` mapping |
| `test_feed.py` | Bounded queue, drop accounting, rejection counters |
| `test_event_runtime.py` | Warmup flags, calibration wiring, candidate ledger |
| `test_paper_execution.py` | Open/hold/settle, draw handling, late estimates, unresolved |
| `test_storage.py` | Run store, journals, candidate ledger paths |
| `test_sync_pocket.py` | Pinned hashes, import rewrite, idempotency, conflict handling |

Helpers: `paper_helpers.py` builds settings and trades for the paper tests.

---

## Stale Modules (delete in A0)

`test_backtest`, `test_config`, `test_execution`, `test_features`, `test_labels`, `test_models`, `test_profile`, `test_replay`, `test_reports`, `test_router`, `test_runtime`, `test_sampler`, `test_store`, `test_stream`, `test_timeframes`, and `helpers.py`.

They describe the removed candle-close pipeline. Keeping them makes the suite look larger and makes the first real failure noise.

---

## What Is Not Covered

- No integration test against a live broker socket.
- No fixture-driven test of the planned history protocol (arrives with A3).
- No test of broker order placement (arrives with A6, against a fake transport).
- No test of the dataset store (arrives with B1).
- No long-running soak test of the receiver.

---

## Testing Rules

1. Tests never touch the network or an account.
2. The broker API is tested through `FakeTransport`, never a real socket.
3. Wire frames are pinned fixtures; a protocol test loads a fixture, not a literal from memory.
4. Time is injected; no `sleep` in unit tests.
5. A test asserting a settlement must state the entry price, exit price, direction, and outcome.

---

## Documentation Checks

```powershell
.\.venv\Scripts\python.exe tools\check_docs.py
```

Enforces:

1. Every markdown file under `docs/` carries a status label.
2. Every relative link resolves.
3. Every doc is reachable from `docs/index.md`.
4. A `Current` doc does not reference removed code: deleted modules, deleted commands, the orphaned TOML configuration, or the removed feature-stack names.

Rule 4 exists because the previous doc set claimed `Current` while describing deleted code.

---

## Related Documentation

- [Components](02_COMPONENTS.md)
- [Runtime and Entry Point](11_RUNTIME_AND_ENTRYPOINT.md)
- [Limitations and Backlog](10_LIMITATIONS_AND_BACKLOG.md)

---

*Last updated: 2026-12-12*
