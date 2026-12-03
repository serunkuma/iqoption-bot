# Phase 1 — Tick Capture Hardening

Status: Historical

> This plan belongs to the retired IQ-specific analytical pipeline. The existing extension and receiver already provide tick-by-tick input. The IQ-specific collector and Pocket Auto training export remain active work in [Tick Runtime Rebuild](tick-runtime-rebuild.md).

> The checkboxes below are a historical implementation record, not the active IQ task list.

---

## Scope

- Preserve the confirmed contract: each accepted `candle-generated` message represents one price tick; the event name is a naming convention.
- Record receipt time and event time.
- Persist accepted event records and finalized candles.
- Add data-quality checks and counters.
- Replace hard-coded constants with configuration.
- Expand tests.
- Correct documentation terminology.

Out of scope: candle aggregation, AMT features, ML, execution.

---

## Tasks

### Contract and timestamps

- [ ] Capture a representative raw sample of frames.
- [ ] Document every field that appears.
- [x] Decide the timestamp: one local receipt time per tick.
- [x] Stamp `received_at` on every accepted frame.
- [x] Document the timestamp decision in [Tick Stream Contract](../data/01_TICK_STREAM.md).
- [ ] Confirm that `at` can stay ignored without losing information.
- [x] Confirm with the project owner that accepted `candle-generated` messages represent individual price ticks; the event name is a naming convention (2026-12-03).

### Persistence

- [x] Persist sequenced events in hourly Parquet parts.
- [x] Record `received_at`, `active_id`, `price`, sequence, and the raw payload.
- [x] Persist finalized candles and recover stream state.
- [ ] Record `session_id` and `connection_id`.
- [x] Add file-based build/diagnose and persisted-stream candle replay.
- [ ] Add retention and disk-usage policy.

### Data quality

- [x] Count duplicate timestamp/price pairs and out-of-order rows in file diagnostics; preserve events.
- [x] Reject naive timestamps, non-numeric prices, and non-positive prices.
- [ ] Count received, accepted, rejected, malformed, and late frames at the receiver.
- [x] Add duplicate counting without deduplication.
- [x] Add out-of-order detection.
- [ ] Add gap and reconnect records.
- [ ] Add per-`active_id` message-rate tracking.
- [ ] Expose counts in logs or a metrics endpoint.

### Configuration

- [x] Add `config/default.toml`.
- [x] Validate configuration at startup.
- [ ] Support environment overrides.
- [ ] Move host, port, buffer size, data directory, log level, and asset-map path out of the receiver module.
- [x] Add `.env` and local data paths to `.gitignore`.

### Code quality

- [ ] Add structured logging.
- [x] Add tests for malformed frames, missing fields, duplicates, and invalid asset maps.
- [ ] Add an integration test that starts the receiver and sends multiple frames.
- [ ] Add a basic health check.
- [x] Document extension queue-loss behaviour.

### Documentation

- [x] Correct the README wording from "candle history" to "raw tick buffer".
- [x] Update the system overview with verified findings.
- [ ] Record the sample session in `docs/research/`.
- [x] Update `AGENTS.md` with decisions made.

---

## Deliverables

- Verified tick contract (partial).
- Hourly event/candle Parquet parts with state recovery (implemented).
- File-based offline build plus streaming-event candle replay (implemented).
- Duplicate/file diagnostics and streaming gap/late-event counters are implemented; richer receiver-level metrics remain open.
- `config/default.toml` and validation (done).
- Expanded tests (done).
- Updated docs (done).

---

## Acceptance Criteria

- [x] Project owner confirmed the per-tick meaning of accepted frames; see [Tick Runtime Rebuild](tick-runtime-rebuild.md).
- [ ] `at` semantics are documented.
- [x] A stream-store restart recovers persisted sequence/state; rolling features warm up again.
- [x] Persisted events can be replayed to compare rebuilt and recorded candles.
- [ ] Duplicate, gap, and late-tick counts are visible at capture time.
- [ ] Configuration changes do not require code edits.
- [x] Tests cover malformed and edge-case frames.
- [x] Documentation distinguishes persisted streaming candles from offline rebuilt snapshots.

---

## Dependencies

- None. This is the foundation phase.

---

## Related Documentation

- [Limitations and backlog](../system/10_LIMITATIONS_AND_BACKLOG.md)
- [Tick stream contract](../data/01_TICK_STREAM.md)
- [Runtime and entry point](../system/11_RUNTIME_AND_ENTRYPOINT.md)
- [System overview](../system/01_OVERVIEW.md)
- [Testing strategy](../system/05_TESTING.md)

---

*Last updated: 2026-11-21*
