# System Overview

Status: Current

> What runs today, what is borrowed, and what is planned. IQ Option Bot trades IQ Option and is not Pocket Auto v3.

---

## Current Architecture

```text
IQ Option Traderoom
  -> chrome-extension/inject.js       (MAIN world; wraps window.WebSocket, forwards every frame)
  -> window.postMessage               (source = IQ_CAPTURE, direction = in | out)
  -> chrome-extension/content.js      (isolated world; validates sender, forwards, reconnects)
  -> ws://127.0.0.1:<bridge.port>     (default 8766; configured per Chrome profile)
  -> iqoption_api/transport.py        (one bridge: envelope, frame memory, sinks, send path)
  -> iqoption_api/ticks.py            (per-asset subscription: received_at, stale guard, queues)
  -> engines/market/                  (normalize to TickData; resolve the configured asset)
  -> engines/signal/                  (Data Engine + the selected signal engine)
  -> engines/execution/               (paper local settlement or demo broker order/settlement)
  -> run journals, telemetry, report, run store
```

Account-based execution. Schema 5 `settings.json` declares five lanes, named signal sets, and accounts (`demo`, `live1`); `runner.py <account>` trades normally (`demo` demo orders or `live` real orders on the pinned balance). `--paper` settles locally with the account risk; `--signal-only` journals signals/risk without orders; `--test` selects the local gitignored `settings.test.json` sandbox.

---

## Layers and Ownership

| Layer | Code | Ownership |
|---|---|---|
| Tick ingress | `chrome-extension/`, `iqoption_api/transport.py`, `iqoption_api/ticks.py` | unique to IQ Option Bot |
| Data Engine | `engines/data/` | concept borrowed from the donor; absorbed as IQ code |
| Signal Engine | `engines/signal/` | concept borrowed from the donor; absorbed as IQ code |
| Execution Engine | `engines/execution/` | unique to IQ Option Bot |
| Storage and telemetry | `engines/storage/`, `engines/runtime/`, `engines/telemetry/` | IQ |

The absorbed code is ordinary IQ-owned source. The one-off absorption is recorded in the [Donor Absorption Record](../reference/DONOR_ABSORPTION.md); there is no sync contract.

---

## Planned Additions

| Addition | Purpose | Doc |
|---|---|---|
| `tools/history_data` | Broker history by scrolling | [Broker History](../data/10_BROKER_HISTORY.md) |
| Dataset store | Append-only training corpus | [Dataset Store](../data/11_DATASET_STORE.md) |
| IQ models | Trained on IQ ticks, IQ-owned artifacts | [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md) |

---

## Scope

**In scope now:** one asset, tick capture, signal evaluation, paper settlement, demo Blitz placement and settlement, journals, reports, replay.

**Out of scope:** multi-asset rotation, martingale, session/loss caps (owner disabled the loss cap), and a validated edge.

---

## Verified Versus Assumed

| Item | State |
|---|---|
| Extension forwards IQ frames to the bridge | verified |
| Frames contain usable prices | verified |
| Tick subscriptions fan one stream out to several assets | implemented; not yet observed on more than one asset |
| Frame semantics, cadence, completeness | unverified |
| Profile features informative on OTC | hypothesis |
| Any edge over payout breakeven | not demonstrated |

---

## Related Documentation

- [Components](02_COMPONENTS.md)
- [Configuration](03_CONFIGURATION.md)
- [Data Pipeline](07_DATA_PIPELINE.md)
- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [Limitations and Backlog](10_LIMITATIONS_AND_BACKLOG.md)

---

*Last updated: 2026-12-14*
