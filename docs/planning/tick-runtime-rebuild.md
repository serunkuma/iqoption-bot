# IQ Option Tick Runtime Rebuild

Status: Planning

> This is the agreed plan for rebuilding the IQ Option runner around Pocket Auto v3's tick-driven runtime. No implementation in this plan is complete until its acceptance checks pass.

## Agreed Direction

- Keep all IQ Option integration, configuration, tooling, tests, and documentation in this repository.
- Rebuild the root `runner.py` as a thin command-line composition root.
- Process the receiver's accepted messages tick by tick.
- Vendor the required Pocket Auto v3 data/signal parts into `pocket_core/` through `tools/sync_pocket.py`; keep IQ-owned adapters under `iqoption_bot/engines/`.
- Start with one configured instrument, while keeping interfaces asset-aware.
- Use IQ's `settings.json` for explicit per-asset event-engine configuration, including required tick size; fail startup when a required value is absent rather than inferring it from ticks.
- Support Pocket Auto's `manual` and `trained` event-engine modes in IQ as alternatives; select exactly one mode per runtime. Default to `manual`; `trained` requires an imported compatible artifact and fails closed otherwise. Training code and model creation remain in Pocket Auto 3.
- Use the event-driven engine's setup configuration, not Pocket Auto's separate legacy model suite (`mean_reversion`, `continuation`, `elite_scalping`, or `elite_position`). Keep all event setups enabled by the selected event-engine configuration; do not create an IQ-specific setup list.
- The first runnable path is tick → Pocket Auto signal → IQ-side log. It must not place orders.
- Develop against a local Pocket Auto checkout, then pin an exact Git revision for reproducible installs.
- Export trained `.joblib` artifacts and their manifests from Pocket Auto 3 into an IQ-managed runtime location; do not train or promote models in IQ.
- Provide a copy/import script that extracts and copies a `.joblib` artifact and its manifest from Pocket Auto 3 into an immutable, versioned IQ-managed location. The manifest declares compatible assets; one artifact may support multiple assets.
- Select one trained artifact per runtime and validate at startup that every configured asset appears in that artifact's compatible-asset list.
- Keep manual event-engine calibration in an IQ-owned static file that mirrors Pocket Auto's schema; validate it through an explicit adapter and do not read Pocket Auto's config by machine-specific path.
- Make the IQ data collector save Pocket Auto's native training input format after its exact input contract is verified.
- Preserve both raw receiver ticks and the normalized Pocket Auto-native training export so the native dataset can be regenerated if its schema changes.
- Keep collected raw and normalized data until explicitly reviewed and deleted; do not apply automatic retention or cleanup in the first collector.
- Use the Chrome extension and its two-way local communication with IQ scripts as the eventual execution boundary; the extension reports acknowledgements and broker results.
- After paper verification, the first order-capable mode is demo-account execution through the extension. Live execution remains a separate, later gate.
- Require both IQ's explicit demo mode and extension-reported demo-account status before sending an order; unknown or live account status keeps execution disabled.
- Use a fixed IQ-owned demo stake with a hard configured maximum for the first order-capable phase; do not couple initial placement to Pocket Auto risk or martingale sizing.
- Require explicit valid demo-stake and maximum values (`0 < stake <= maximum`); missing or invalid values keep execution paper/local.
- In the demo-only order-capable phase, submit valid signals automatically once all configured safety guards pass; do not add a per-order human confirmation step.
- Allow at most one outstanding order per instrument; block new orders while a prior order is pending or unresolved.
- Keep extension progress distinct: a receipt acknowledgement confirms command delivery only; separate correlated order-state events and a later settlement result report execution and outcome.
- Treat extension-reported broker settlement as authoritative. A timeout may produce a separately labelled tick-derived estimate, never a broker-reported result.
- Retire the old IQ-specific AMT/ML runtime and research path. Review generated artifacts and raw captures separately; do not delete broad data directories as part of code cleanup.

## Legacy Planning Disposition

The old phases are not marked as completed IQ work merely because Pocket Auto provides similar capabilities. They are archived as plans for the retired IQ-specific AMT/ML implementation.

| Old planning area | Disposition | Remaining IQ-owned work |
|---|---|---|
| Phase 1 — tick capture | Historical; the browser extension and receiver already provide the tick stream | Build the IQ-specific collector, native-format export, and operational controls |
| Phase 2 — candles and AMT | Historical; do not rebuild this analytical stack in IQ | Implemented: feed IQ ticks into the vendored `DataEngine` + `TriggerEngine`; paper execution and local-tick settlement are in the paper slice |
| Phase 3 — ML training and validation | Historical; model training stays in Pocket Auto 3 | Model package sync/import and a paper-only manifest are implemented; live promotion and retraining remain Pocket-side |
| Phase 4 — candle-close ML execution | Historical; superseded by the event-engine and paper-execution design | Implemented for paper; IQ-owned extension order commands, acknowledgements, and broker-result resolution remain future work |

## Package Boundary

Pocket Auto v3 code is vendored into the top-level `pocket_core/` package with imports rewritten to the `pocket_core` namespace. IQ-owned code lives under the unique package `iqoption_bot`, including `iqoption_bot/engines/`. There is no root-level `engines` package in IQ Option.

Do not:

- Add another importable root-level `engines` package in IQ Option.
- Hand-edit `pocket_core/`. Change the Pocket source or `tools/pocket_sync.json` and re-sync.
- Import or run Pocket Auto's root `runner.py`; IQ's runner owns its process lifecycle.
- Make IQ configuration masquerade as Pocket Auto settings. Use a typed configuration adapter and fail explicitly for unsupported settings.
- Treat Pocket Auto confidence as a calibrated probability or route it through the retired IQ expected-value router.
- Add ML training or model-promotion commands to IQ. IQ documentation may explain how to invoke Pocket Auto's trainer and import its artifact, but training itself stays there.

The local Pocket checkout path is a development input, not a hard-coded machine path. `tools/pocket_sync.json` pins the source hashes and `pocket_core/SYNC_MANIFEST.json` records the source commit. The sync is explicit, testable, and fails with an actionable error when the selected source or pinned hash is unavailable or incompatible.

## Target Layout

```text
runner.py                         # New CLI and composition root
settings.json                     # Required IQ runtime and per-asset event-engine settings
pocket_core/                      # Vendored Pocket Auto v3 event-lane snapshot (generated)
  SYNC_MANIFEST.json              # Source commit, concepts version, and hashes
components/
  receiver.py                     # Existing IQ tick receiver; remains upstream
iqoption_bot/
  __init__.py
  config.py                       # IQ runtime config and Pocket settings adapter
  contracts.py                    # IQ-side normalized tick and signal boundary
  engines/
    runtime.py                    # Tick lifecycle and component wiring
    pocket_auto.py                # Adapter around Pocket Auto runtime APIs
    signals.py                    # Signal normalization and serialization
    extension_bridge.py           # Two-way execution commands, acknowledgements, results
    settlement.py                 # Broker-reported outcome handling
    output.py                     # IQ-owned signal logging/journal boundary
config/
  signal_event/                   # Static IQ-owned calibration mirroring Pocket Auto's schema
models/                           # Imported, versioned Pocket Auto artifacts; never trained here
tools/
  check_docs.py                   # Retain and maintain repository documentation checks
  collect_ticks.py                # IQ receiver-backed capture/export command
  import_model.py                 # Validate/copy a Pocket Auto artifact and manifest
  pocket_sync.json                # Pocket source allowlist and pinned hashes
  sync_pocket.py                  # pocket_core sync, rewrite, and conflict tool
  ...                             # Focused operator/dev commands as needed
tests/
  test_config.py
  test_sync_pocket.py
  test_tick_runtime.py
  test_pocket_auto_adapter.py
  test_extension_bridge.py
  test_settlement.py
```

The tree is provisional: create only modules needed by an implementation phase. `tools/` already exists and should be refocused, not replaced wholesale.

## Runtime Flow

```text
Chrome extension
  → components.receiver (received_at)
  → IQ tick normalization and active_id filter
  → pocket_core DataEngine.on_tick → MarketSnapshot
  → pocket_core RuntimeState + CandidateLedger.on_tick
  → TriggerEngine.update_from_context
  → TriggerEngine.generate_signal
  → IQ paper execution: one trade, fixed stake, local-tick settlement
  → IQ run journals, status heartbeat, session archive
  → [later phase] extension command → acknowledgement/order state
  → [later phase] broker-reported result → IQ settlement record
```

`runner.py` owns startup, shutdown, CLI parsing, and dependency construction. The IQ receiver remains responsible for the browser transport. The IQ runtime adapter translates accepted receiver messages into `pocket_core` typed ticks, updates the data context, invokes the vendored event trigger directly, and returns an IQ-owned paper decision. It does not add `ModelRunner` or reimplement the event engine.

Do not invent values for required Pocket Auto state or settings. The adapter work must first map actual required fields and supported configuration. If required state cannot be built correctly, startup or tick processing must report the incompatibility rather than emit a success-shaped signal.

## Stubbing and Implementation Phases

### Phase 0 — Dependency, event-engine, and extension API spike

1. Run the IQ-owned `tools/sync_pocket.py` against a local Pocket Auto checkout; do not modify the Pocket repository.
2. Verified: the IQ paper adapter calls `TriggerEngine.update_from_context` and `generate_signal` directly; `ModelRunner` is not vendored or used for the event lane.
3. Audit `RuntimeState` construction, trained artifact/manifest loading, chain storage, and event initialization; do not initialize the legacy model suite for this runtime.
4. Inspect the Chrome extension protocol for the future command, acknowledgement, order-state, and broker-result messages; do not add placement behavior in this phase.
5. Record the pinned source and model hashes plus the source commit in `pocket_core/SYNC_MANIFEST.json`; verify that the IQ package layout does not shadow Pocket Auto's top-level `engines`.

**Exit check:** a clean environment can import and instantiate both selected event-engine modes using explicit configuration, with Redis and broker execution disabled; the extension's existing communication contract and missing execution/result capabilities are documented.

### Phase 1 — Typed IQ shell and no-op stubs

1. Add `iqoption_bot` and the nested `iqoption_bot/engines` package.
2. Add validated IQ runtime configuration, IQ-owned manual calibration, and normalized tick/signal contracts.
3. Add the new root `runner.py` with `--help`, config validation, and an explicit `run` command.
4. Add `TickRuntime` lifecycle methods and narrow adapter interfaces. Unimplemented operations raise clear `NotImplementedError` or configuration errors; they do not silently drop input.
5. Add fake-component tests for startup, one-tick dispatch, shutdown, and unsupported modes.

**Exit check:** CLI and stubs are importable and testable without a broker session; unsupported operations fail visibly.

### Phase 2 — Tick-to-signal vertical slice

1. Connect the existing receiver sink to the IQ tick runtime.
2. Normalize each accepted frame once, preserving asset identity, price, `received_at`, and arrival order.
3. Update the vendored `DataEngine`, `RuntimeState`, and candidate ledger for every accepted tick.
4. Invoke `TriggerEngine.update_from_context` and `TriggerEngine.generate_signal`; preserve no-signal outcomes as normal, explicit results.
5. Journal signals, candidates, and rejections through IQ-owned storage.
6. Paper execution: one open trade, fixed configured stake/payout, local-tick settlement, grace/late/unresolved states, and no broker orders. Start with the imported `trained` package; exercise `manual` only as a diagnostic.

**Exit check:** a deterministic fixture causes ordered runtime updates, readiness progresses, a signal opens one paper trade, settlement or unresolved is recorded, and no broker API can be reached.

### Phase 3 — IQ data collection and Pocket Auto training workflow

1. Add an IQ-specific tick collector using the existing extension/receiver path; do not depend on BinaryOptionsTools.
2. Preserve raw receiver ticks and write a separate Pocket Auto-native export after confirming its exact training input schema; retain instrument, timestamps, sequence/order, and provenance as required. Do not automatically delete either output.
3. Document the IQ workflow: collect and export data here, invoke training in Pocket Auto 3, export a versioned `.joblib` plus manifest, then import and validate it here.
4. Add an IQ-side copy/import script that extracts and copies the artifact and manifest, validates their compatibility, and does not train, rewrite, or automatically promote the model. At runtime, select one artifact and fail startup if any configured asset is not listed as compatible.

**Exit check:** a captured IQ dataset passes the confirmed Pocket Auto input contract; the documented workflow creates and imports a compatible artifact without any IQ training code.

### Phase 4 — Extension-mediated execution

1. Define a versioned two-way local protocol for Python execution commands and extension acknowledgements/order-state responses, including an account-status handshake.
2. Add command identity, validation, timeout, duplicate/reconnect handling, and explicit rejected/unknown states. Treat receipt acknowledgement, order-state events, and settlement as separate correlated messages.
3. Keep the extension as the IQ execution adapter; do not introduce a broker API dependency.
4. Retain paper as the initial default. The first order-capable mode is demo-only; live execution is excluded from this implementation phase.
5. Require runner demo mode and an extension-confirmed demo account before enabling commands; remain paper-only if account status is missing, unknown, or live.
6. Require explicit valid IQ demo-stake and maximum values (`0 < stake <= maximum`); otherwise remain paper-only. Reject any command exceeding the maximum.
7. Automatically submit validated demo commands after all guards pass; do not require a separate operator click per order.
8. Enforce one outstanding order per instrument, including while its state is pending or unresolved.

**Exit check:** test extension clients can receive a command and return a matching acknowledgement/state; command dispatch is blocked unless both demo checks pass; reconnects and timeouts never turn an unknown result into a success.

### Phase 5 — Broker-reported settlement

1. Accept settlement results reported by the extension as the authoritative outcome when available.
2. Correlate results to IQ-generated command/trade IDs and persist entry, expiry, broker result, timestamps, and source evidence.
3. If no broker result arrives within 1 second after scheduled expiry, allow a clearly labelled estimate using the first valid receiver tick at or after scheduled expiry, provided it arrives within the 1-second post-expiry grace window; otherwise keep the trade unresolved. Keep both durations configurable.
4. If a broker result later arrives, append reconciliation data while preserving the earlier estimate and its provenance.
5. Represent missing ticks, late, contradictory, or uncorrelated broker results explicitly.

**Exit check:** every acknowledged order reaches a broker-reported terminal state or an explicit unresolved state, with replayable audit records.

### Phase 6 — Pin dependencies and retire legacy IQ research

1. Keep the `pocket_core` allowlist pinned and test a clean-checkout sync from a clean environment. Do not reintroduce an install-time Pocket dependency.
2. Update operator commands and runbooks for the new runner, collector, artifact importer, `pocket_core` sync, and extension bridge.
3. Keep old IQ Phase 1–4 and ML-runtime plans as historical records, removed from active planning.
4. Remove legacy IQ AMT/ML code and documentation in reviewed, named changes.
5. Inventory generated datasets, models, reports, and raw tick captures separately. Preserve or delete each class intentionally; never remove a whole data directory as a shortcut.

**Exit check:** a clean clone can sync the pinned `pocket_core` and model package, run paper inference with local-tick settlement, capture/export compatible ticks, and pass focused tests; docs no longer instruct users to run deleted commands.

## Testing Plan

- Unit tests for configuration validation, tick normalization, timestamp conversion, ordering, and signal serialization.
- Unit tests for the `pocket_core` sync: pinned hashes, import rewrite, idempotency, conflict handling, unsafe target paths, and missing allowlist dependencies.
- Adapter contract tests with fake `DataEngine`/`TriggerEngine` or deterministic ticks; assert exactly one update per accepted tick and explicit handling of rejected/invalid input.
- Integration smoke tests for the trained package against the pinned `pocket_core` snapshot using deterministic ticks and no Redis or broker connection.
- Paper execution tests for one-open-trade, win/loss/draw, late estimate, unresolved, expired signals, and fixed payout.
- Data collector round-trip test against Pocket Auto's confirmed native training input schema.
- Collector test proving raw receiver data is preserved alongside its normalized training export.
- Runner lifecycle test covering startup failure, paper execution, and orderly shutdown.
- Extension protocol tests for receipt acknowledgements versus order states, duplicate commands, disconnects, timeouts, and broker-reported settlement.
- Safety tests proving missing, unknown, or live extension account status blocks order dispatch even when IQ is configured for demo mode.
- Safety tests proving order dispatch rejects a stake above the IQ-configured maximum.
- Safety tests proving missing or invalid stake configuration prevents order-capable startup.
- Safety tests proving a pending or unresolved order blocks a second order for the same instrument.
- Safety test proving the first-slice runner cannot invoke extension placement or live execution; later order-capable tests use demo mode only.
- Run the repository docs checker after documentation changes.

## Open Before Implementation

- Which additional Pocket modules (proposal models, `ModelRunner`, arbiter) are needed only if the event lane is extended; the paper event lane calls `TriggerEngine` directly.
- Which live-only Pocket artifact manifest fields and approval rules IQ must enforce after paper review; paper uses a generated `promotion_scope: "paper"` manifest.
- How IQ reviews and promotes the package `sessions/` archives; no automatic adoption is allowed.
- The exact Pocket Auto native tick-training input contract and IQ collector output partitioning/retention.
- The deployment-specific fixed demo stake and its hard maximum values.
- The extension command and broker-result message schemas, and how to represent fills, rejection, expiry, and unresolved state.
- Raw and normalized collector partitioning and naming conventions.
