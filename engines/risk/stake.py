"""Fixed-stake policy for the first paper lane."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FixedStakePolicy:
    stake: float

    def __post_init__(self) -> None:
        if float(self.stake) <= 0:
            raise ValueError("Fixed stake must be positive")

    def amount(self) -> float:
        return float(self.stake)
