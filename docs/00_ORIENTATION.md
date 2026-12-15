# Orientation

Status: Current

> Start here. This document explains the four layers, what is proven versus assumed, and the order to read the rest.

---

## 1. What This Is

A local research system that captures IQ Option ticks over a WebSocket, derives market context with an event engine, and settles **paper** trades. It does not place broker orders yet.

```text
IQ Option page -> extension -> bridge -> subscription -> Data Engine -> Signal Engine -> execution (paper or demo) -> report
```

Each arrow is a module with a documented contract and its own tests. `runner.py` wires them together.

**What it is not:** a real-money trading bot. Demo Blitz orders are wired, but there is no real-money path, no complete risk manager (no session or daily-loss caps), and no demonstrated edge on real data.

### IQ Option Bot is not Pocket Auto v3

Pocket Auto v3 is a separate project for a different broker. It solved feature construction, signal generation, and model training. This repository borrows **concepts** from it and absorbed the needed engine code into `engines/` once, at a pinned commit; that absorption is recorded in the [Donor Absorption Record](reference/DONOR_ABSORPTION.md). There is no sync contract and no runtime import of the donor.

What is unique here:

1. **Tick ingress** - the bridge and the tick-subscription boundary.
2. **The execution engine** - Blitz orders and broker settlement through `iqoption_api/`.

IQ trains its own models on its own data. No Pocket-trained artifact is imported.

---

## 2. The Four Layers

| Layer | Responsibility | Code | Doc |
|---|---|---|---|
| Tick ingress | Observe the page socket, validate, stamp `received_at`, fan out per asset | `chrome-extension/`, `iqoption_api/transport.py`, `iqoption_api/ticks.py` | [Tick Stream](data/01_TICK_STREAM.md) |
| Data Engine | Ticks → candles, tick profiles, market snapshot | `engines/data/` via `engines/signal/runtime.py` | [Paper Runtime](system/18_PAPER_RUNTIME_AND_ENGINES.md) |
| Signal Engine | Snapshot → candidate events | `engines/signal/` | [Paper Runtime](system/18_PAPER_RUNTIME_AND_ENGINES.md) |
| Execution Engine | Paper settlement now; Blitz orders next | `engines/execution/`, planned `iqoption_api/` | [Execution](system/14_EXECUTION_AND_RESOLUTION.md) |

---

## 3. The Two Data Paths

They are deliberately separate.

```text
Live:
IQ Option page -> extension -> bridge -> subscription -> TickData
  -> Data Engine -> snapshot
  -> TriggerEngine -> candidate signal
  -> paper execution -> journals

Planned research:
broker history -> iqoption_api/ -> dataset store (broker_seed)
live ticks   -> subscription -> dataset store (live)
  -> IQ feature extraction -> labels -> IQ-owned model -> paper, then demo
```

**Key rule:** the training corpus is IQ-collected ticks. Tick-profile features exist only in the tick stream, and broker history serves candles. History is context and backfill; it is not the training set. See [Active Build Plan](planning/active-build-plan.md).

---

## 4. What Is Proven, What Is Assumed

| Claim | Status |
|---|---|
| The extension forwards IQ Option frames to the bridge | Proven - console shows live prices |
| Frames arrive with usable prices | Proven |
| A subscription delivers ticks for one `active_id` only | Proven in tests; every open tab feeds the same bridge |
| Several lanes run side by side in one process | Proven in tests; live five-chart streaming unverified |
| Frame semantics, tick cadence, feed completeness | **Unverified** |
| AMT-style profile features carry information on OTC | **Hypothesis**, not validated |
| A model can beat the payout breakeven | **Not demonstrated** |
| Broker history is retrievable and complete | **Unknown** until probed |
| Blitz rounds expire at `created + expiration_size` | Verified from two live orders; the `expired` field sent is advisory |

Nothing in this repository so far produces a result distinguishable from noise. Treat every reported metric as a smoke test, not evidence.

---

## 5. Trading Scope

- **Blitz only**: rolling expiry of 30 s or more; the broker sets `created + expiration_size`.
- **Demo account first.**
- One position per asset, a fixed stake, no martingale; up to `max_open_trades` assets at once.
- Every traded asset needs its own open IQ chart.
- Payout-aware evaluation is mandatory: accuracy below `1 / (1 + payout)` loses money.

---

## 6. Reading Order

1. This document.
2. [Configuration](system/03_CONFIGURATION.md) — what `settings.json` controls.
3. [Paper Runtime and Engines](system/18_PAPER_RUNTIME_AND_ENGINES.md) — the runnable path end to end.
4. [Tick Stream](data/01_TICK_STREAM.md) — what one tick means here.
5. [Active Build Plan](planning/active-build-plan.md) — what comes next and what "done" means.
6. [IQ Option API](system/19_IQ_OPTION_API.md) — the broker boundary being built.
7. [IQ Model Ownership](system/20_IQ_MODEL_OWNERSHIP.md) — how IQ trains and versions its own models.

---

## 7. Where Things Live

```text
runner.py                  entry point
settings.json              configuration
engines/                  contracts, data, events, market, signal, execution, risk, storage, telemetry
iqoption_api/             bridge, frame shapes, tick subscriptions, Blitz orders
chrome-extension/         MV3 capture extension (configurable bridge port; default ws://localhost:8766)
data/                     local artifacts (gitignored)
```

---

## Related Documentation

- [Index](index.md)
- [Agent Guide](../AGENTS.md)
- [System Overview](system/01_OVERVIEW.md)
- [Limitations and Backlog](system/10_LIMITATIONS_AND_BACKLOG.md)

---

*Last updated: 2026-12-14*
