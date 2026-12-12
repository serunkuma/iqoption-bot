"""Shared rolling physics derived from the live tick stream.

This mirrors the legacy ``PhysicsTracker`` formulas so ``PhysicsRiskGate``
thresholds keep their original units while the input moves from the 60-second
window to the canonical snapshot. The tracker keeps a rolling tick history, so
values do not reset at 1-minute candle boundaries.
"""

from __future__ import annotations

import math
from collections import deque
from typing import Deque, Optional, Tuple

from pocket_core.data.snapshot import MarketPhysics


VELOCITY_WINDOW_TICKS = 10
MOMENTUM_DECAY = 0.95
ACCELERATION_SMOOTHING = 0.7


class RollingPhysics:
    """Legacy-compatible velocity/acceleration/momentum tracker."""

    def __init__(self) -> None:
        self._prices: Deque[float] = deque(maxlen=VELOCITY_WINDOW_TICKS)
        self._ticks: Deque[Tuple[float, float]] = deque(maxlen=VELOCITY_WINDOW_TICKS)
        self._abs_velocities: Deque[float] = deque(maxlen=VELOCITY_WINDOW_TICKS)
        self._last_velocity = 0.0
        self._last_acceleration = 0.0
        self._last_momentum = 0.0
        self.state = MarketPhysics()

    def reset(self) -> None:
        self._prices.clear()
        self._ticks.clear()
        self._abs_velocities.clear()
        self._last_velocity = 0.0
        self._last_acceleration = 0.0
        self._last_momentum = 0.0
        self.state = MarketPhysics()

    def update(self, price: float, timestamp: float) -> MarketPhysics:
        if not math.isfinite(price) or price <= 0 or not math.isfinite(timestamp):
            return self.state

        if self.state.last_price == 0.0:
            self._prices.append(price)
            self._ticks.append((timestamp, price))
            self.state = MarketPhysics(
                last_price=price,
                last_timestamp=timestamp,
                tick_count=1,
            )
            return self.state

        price_delta = price - self.state.last_price
        time_delta = timestamp - self.state.last_timestamp
        if time_delta <= 0:
            time_delta = 0.001

        velocity = price_delta / time_delta
        acceleration = velocity - self._last_velocity
        acceleration = (
            acceleration * ACCELERATION_SMOOTHING
            + self.state.acceleration * (1 - ACCELERATION_SMOOTHING)
        )
        momentum = velocity + self.state.momentum * MOMENTUM_DECAY
        roc = price_delta / self.state.last_price * 100.0
        volatility = self._volatility()
        jerk = acceleration - self._last_acceleration

        momentum_5 = 0.0
        if len(self._ticks) >= 2:
            lookback = min(5, len(self._ticks))
            past_time, past_price = self._ticks[-lookback]
            span = timestamp - past_time
            if span <= 0:
                span = 0.001
            momentum_5 = (price - past_price) / span

        momentum_slope = (momentum - self._last_momentum) / max(time_delta, 0.001)
        momentum_flip = (self._last_momentum >= 0 and momentum < 0) or (
            self._last_momentum < 0 and momentum >= 0
        )
        momentum_exhaustion = False
        if abs(momentum) > 0:
            momentum_exhaustion = abs(acceleration) > abs(momentum * 0.5)

        abs_vel = abs(velocity)
        max_recent = max(self._abs_velocities) if self._abs_velocities else abs_vel
        energy_score = min(1.0, abs_vel / max(max_recent, abs_vel, 1e-9))

        momentum_decay = 0.0
        if abs(self._last_momentum) > 0:
            momentum_decay = max(
                0.0,
                (abs(self._last_momentum) - abs(momentum))
                / (abs(self._last_momentum) + 1e-6),
            )
        opposing_deceleration = 0.0
        if (velocity > 0 and acceleration < 0) or (velocity < 0 and acceleration > 0):
            opposing_deceleration = min(
                1.0, abs(acceleration) / (abs(velocity) + 1e-6)
            )
        exhaustion_score = min(
            1.0, momentum_decay * 0.7 + opposing_deceleration * 0.3
        )

        self.state = MarketPhysics(
            velocity=velocity,
            acceleration=acceleration,
            momentum=momentum,
            rate_of_change=roc,
            volatility=volatility,
            jerk=jerk,
            energy_score=energy_score,
            exhaustion_score=exhaustion_score,
            last_price=price,
            last_timestamp=timestamp,
            tick_count=self.state.tick_count + 1,
            momentum_5=momentum_5,
            momentum_slope=momentum_slope,
            momentum_flip=momentum_flip,
            momentum_exhaustion=momentum_exhaustion,
            micro_noise=self.state.micro_noise,
        )

        self._prices.append(price)
        self._ticks.append((timestamp, price))
        self._abs_velocities.append(abs_vel)
        self._last_velocity = velocity
        self._last_acceleration = acceleration
        self._last_momentum = momentum
        return self.state

    def _volatility(self) -> float:
        if len(self._prices) < 2:
            return 0.0
        prices = list(self._prices)
        mean = sum(prices) / len(prices)
        variance = sum((price - mean) ** 2 for price in prices) / len(prices)
        return variance ** 0.5
