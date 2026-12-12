# Orientation

Status: Current

> Start here. This document explains the four layers, what is proven versus assumed, and the order to read the rest.

---

## 1. What This Is

A local research system that captures IQ Option ticks over a WebSocket, derives market context with a vendored event engine, and settles **paper** trades. It does not place broker orders yet.

```text
IQ Option page -> extension -> receiver -> Data Engine -> Signal Engine -> paper settlement
```

Each arrow is a module with a documented contract and its own tests. `runner.py` wires them together.

**What it is not:** an order-executing trading bot. There is no broker adapter, no complete risk manager, no kill switch, and no demonstrated edge on real data.

### IQ Option Bot is not Pocket Auto v3

Pocket Auto v3 is a separate project for a different broker. It solved feature construction, signal generation, and model training. This repository borrows **concepts** from it and vendors the needed engine code into `pocket_core/` as a pinned snapshot.

What is unique here:

1. **Tick ingress** — the WebSocket / receiver boundary.
2. **The execution engine** — Blitz orders and broker settlement through `iqoption_api/`.

IQ trains its own models on its own data. No Pocket-trained artifact is imported.

---

## 2. The Four Layers

| Layer | Responsibility | Code | Doc |
|---|---|---|---|
| Tick ingress | Observe the page socket, validate, stamp `received_at` | `chrome-extension/`, `components/receiver.py` | [Tick Stream](data/01_TICK_STREAM.md) |
| Data Engine | Ticks → candles, tick profiles, market snapshot | `pocket_core/` via `engines/signal/runtime.py` | [Paper Runtime](system/18_PAPER_RUNTIME_AND_ENGINES.md) |
| Signal Engine | Snapshot → candidate events | `pocket_core/` | [Paper Runtime](system/18_PAPER_RUNTIME_AND_ENGINES.md) |
| Execution Engine | Paper settlement now; Blitz orders next | `engines/execution/`, planned `iqoption_api/` | [Execution](system/14_EXECUTION_AND_RESOLUTION.md) |

---

## 3. The Two Data Paths

They are deliberately separate.

```text
Live:
IQ Option page -> extension -> receiver -> TickData
  -> pocket_core Data Engine -> snapshot
  -> TriggerEngine -> candidate signal
  -> paper execution -> journals

Planned research:
broker history -> iqoption_api/ -> dataset store (broker_seed)
live ticks   -> receiver     -> dataset store (live)
  -> IQ feature extraction -> labels -> IQ-owned model -> paper, then demo
```

**Key rule:** the training corpus is IQ-collected ticks. Tick-profile features exist only in the tick stream, and broker history serves candles. History is context and backfill; it is not the training set. See [Active Build Plan](planning/active-build-plan.md).

---

## 4. What Is Proven, What Is Assumed

| Claim | Status |
|---|---|
| The extension forwards IQ Option frames to the receiver | Proven — console shows live prices |
| Frames arrive with usable prices | Proven |
| Frame semantics, tick cadence, feed completeness | **Unverified** |
| AMT-style profile features carry information on OTC | **Hypothesis**, not validated |
| A model can beat the payout breakeven | **Not demonstrated** |
| Broker history is retrievable and complete | **Unknown** until probed |
| Blitz rounds expire on the wall-clock minute | Observed on the platform; confirm via the history probe |

Nothing in this repository so far produces a result distinguishable from noise. Treat every reported metric as a smoke test, not evidence.

---

## 5. Trading Scope

- **Blitz only**: fixed one-minute expiry on the wall-clock boundary.
- **Demo account first.**
- One open trade, fixed stake, no martingale.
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
pocket_core/               vendored Data + Signal engine (generated; never edit)
iqoption_api/              planned broker history + execution
iqoption_bot/engines/      market, signal, execution, risk, storage, telemetry
components/receiver.py     tick-feed boundary
chrome-extension/          MV3 capture extension
data/                      local artifacts (gitignored)
```

---

## Related Documentation

- [Index](index.md)
- [Agent Guide](../AGENTS.md)
- [System Overview](system/01_OVERVIEW.md)
- [Limitations and Backlog](system/10_LIMITATIONS_AND_BACKLOG.md)

---

*Last updated: 2026-12-12*
