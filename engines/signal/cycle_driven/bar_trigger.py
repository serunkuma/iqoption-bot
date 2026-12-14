"""Bar-close entry for the cycle engine.

The C8 triggers need intra-minute ticks to measure an entry. When the corpus
is bars only, the engine instead evaluates once per forming candle and enters
at that candle's open. The phase rule decides the side:

- early or mid cycle (``position <= 0.5``) follows the streak;
- late cycle fades the streak.

This is a deliberate reduction of the donor's measured-entry contract. It is
labelled ``trigger_kind = "bar"`` so a report can never confuse it with a
measured C8 trigger.
"""

from __future__ import annotations

from .c8_trigger import TriggerMeasurement
from .cycle import SevenCandleCycle
from .streak import Streak


def measure_bar_trigger(
    streak: Streak,
    cycle: SevenCandleCycle,
    *,
    open_timestamp: float,
    open_price: float,
    elapsed_seconds: float = 0.0,
) -> TriggerMeasurement:
    """Return the phase-rule entry at the forming candle open."""

    if cycle.position <= 0.5:
        state = "accept"
        direction = streak.direction
    else:
        state = "reject"
        direction = -streak.direction
    return TriggerMeasurement(
        evaluated=True,
        trigger_kind="bar",
        state=state,
        direction=direction,
        entry_time=float(open_timestamp),
        entry_price=float(open_price),
        body_atr=0.0,
        velocity_atr=0.0,
        acceleration_atr=0.0,
        elapsed_seconds=float(elapsed_seconds),
        probe_distance_atr=0.0,
        t1_probe=False,
        t2_failed=False,
        t3_body=False,
        t4_velocity=False,
        t5_accel=False,
        t6_time=False,
        t7_failed_velocity=False,
    )


__all__ = ["measure_bar_trigger"]
