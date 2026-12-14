# Signal Engines

Status: Current

> One lane switch, two exclusive engines. The event engine answers "did a market
> event fire?"; the cycle engine answers "where is this run in its phase?".
> Neither has a demonstrated edge.

---

## The Contract

Both engines live under `engines/signal/` and expose the same trigger surface:

```text
update_from_context(tick, state) -> None
generate_signal(tick=..., state=...) -> Signal | None
```

`engines/signal/runtime.py` owns the `DataEngine`, the `RuntimeState`, the
candidate ledger, and the stale-tick guard. `engines/signal/lane.py` builds the
calibration, the optional package, and the trigger. Exactly one engine is
active per process.

```json
"signal": {
  "engine": "cycle_driven",
  "calibration_path": "config/cycle_driven.bch.rule.json"
}
```

`engine` is `event_driven` or `cycle_driven`. The engines are **exclusive**:
they switch, they never stack, and they never both open a paper trade.

---

## Event Engine

`engines/signal/event_driven/`

An auction-event detector plus a weighted decision. It has two modes:

| Mode | Needs an artifact | What decides |
|---|---|---|
| `manual` | no | static weights from the calibration |
| `trained` | yes | a pinned `TrainedPackageEngine` |

The event engine needs real tick profiles for its readiness tier
(`market_ready`), so it cannot be trained on bars alone.

---

## Cycle Engine

`engines/signal/cycle_driven/`

A three-to-seven candle streak is the condition; the seven-candle cycle is the
phase; an entry trigger is the event.

| Trigger mode | Needs intra-minute ticks | Entry |
|---|---|---|
| `c8` | yes | first qualifying tick in the forming C8 |
| `bar` | no | the forming candle's open, once per candle |

`bar` mode is the bars-only evaluation path. It replaces the donor's
measured-entry contract with a phase rule:

- early or mid cycle (`position <= 0.5`) follows the streak;
- late cycle fades the streak.

Every bar entry is labelled `trigger_kind = "bar"` so a report can never
confuse it with a measured C8 trigger.

Modes:

| Mode | Needs an artifact | What decides |
|---|---|---|
| `rule` | no | streak, cycle phase, payout floor, probability floor |
| `trained` | yes | a pinned `CycleModel` |

`config/cycle_driven.bch.rule.json` is the runnable rule lane:
`trigger_mode: "bar"`, `payout_floor: 0.85`, `min_tick_size: 1e-05`.

---

## The Payout Gate

Both lanes are payout-aware. The cycle engine refuses when
`state.payout_rate < calibration.payout_floor`; the lane validates at startup
that `execution.payout >= payout_floor` so the process does not start into a
configuration where every candidate abstains.

Break-even is `1 / (1 + payout)`. At a quoted 0.85 that is 54.05%.

---

## Bars-Only Report

`tools/signal` builds non-overlapping bar-close decisions from the broker
candle corpus and applies the same `decide` function the runtime uses.

```powershell
.\.venv\Scripts\python.exe -m tools signal report --asset BCHUSD-OTC --payout 0.85
```

The report prints candidates, selected rows, win rate with a Wilson interval,
EV at the payout, per-day sessions, and the settlement provenance. Settlement
is the `entry + 60s` candle close — a proxy, not a tick observation.

A rule report is a baseline. It is not evidence of an edge, and it does not
pass the [validation gate](09_MODEL_VALIDATION.md) on a point estimate.

---

## Related Documentation

- [Paper Runtime and Engines](18_PAPER_RUNTIME_AND_ENGINES.md)
- [IQ Model Ownership](20_IQ_MODEL_OWNERSHIP.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [Donor Absorption Record](../reference/DONOR_ABSORPTION.md)

---

*Last updated: 2026-12-14*
