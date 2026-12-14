"""Martingale bust math.

One place owns the sizing arithmetic and the bust budget so the runner, the
backtester, the optimizer and the settings helper cannot drift apart.

Definitions:

* a *bust* is the loss of the last available martingale level, so its cost is
  the sum of every level amount;
* the *bust budget* is the share of the account a single full bust may cost;
* the *expected bust probability* assumes independent trades at one win rate and
  is a planning bound, not a forecast.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

LEVEL_KEYS = ("level_1", "level_2", "level_3")
DEFAULT_BUST_BUDGET_PCT = 0.10
# A bust is the third consecutive loss. This is deliberately independent of
# how many stakes are configured.
BUST_LOSSES = 3


def compute_martingale_amounts(base: float, payout: float = 0.87) -> Dict[str, float]:
    """Derive L2/L3 so a win at any level returns the same net profit as L1.

    ``profit_target = base * payout``
    ``L2 = ceil((L1 + profit_target) / payout)``
    ``L3 = ceil((L1 + L2 + profit_target) / payout)``
    """
    if base <= 0:
        raise ValueError("base must be > 0")
    if payout <= 0:
        raise ValueError("payout must be > 0")
    profit_target = base * payout
    level_2 = math.ceil((base + profit_target) / payout)
    level_3 = math.ceil((base + level_2 + profit_target) / payout)
    return {
        "level_1": float(base),
        "level_2": float(level_2),
        "level_3": float(level_3),
    }


def level_stake_multiplier(multiplier: float, level: int) -> float:
    """Return the conviction factor that applies to a ladder stake.

    The ladder for level > 1 is sized to recover the accumulated loss, so the
    policy multiplier applies only at level 1. Shrinking a recovery step would
    break the ladder arithmetic; the model's level-aware admission floor is what
    makes higher levels more selective.
    """
    try:
        value = float(multiplier)
    except (TypeError, ValueError):
        value = 1.0
    if not math.isfinite(value):
        value = 1.0
    value = max(0.0, min(1.0, value))
    try:
        parsed_level = int(level)
    except (TypeError, ValueError):
        parsed_level = 1
    return 1.0 if parsed_level > 1 else value


def choose_l1_for_bust_target(bust_target: float, payout: float = 0.87) -> float:
    """Largest whole-currency L1 whose full three-level bust fits the target."""
    if bust_target <= 0:
        raise ValueError("bust_target must be > 0")
    safe_l1 = 1.0
    upper = max(1, int(math.floor(bust_target)))
    for candidate in range(1, upper + 1):
        amounts = compute_martingale_amounts(float(candidate), payout)
        if bust_exposure(amounts) <= bust_target:
            safe_l1 = float(candidate)
        else:
            break
    return safe_l1


def _ordered_amounts(amounts: Mapping[Any, float]) -> list:
    values = []
    for index, key in enumerate(LEVEL_KEYS, start=1):
        if key in amounts:
            values.append(float(amounts[key]))
        elif index in amounts:
            values.append(float(amounts[index]))
        elif str(index) in amounts:
            values.append(float(amounts[str(index)]))
    return values


def bust_exposure(amounts: Mapping[Any, float], max_level: int = 3) -> float:
    """Total stake lost by a full bust at ``max_level``."""
    values = _ordered_amounts(amounts)[: max(1, min(3, int(max_level)))]
    return float(sum(values))


@dataclass(frozen=True)
class BustBudget:
    balance: float
    budget_pct: float
    budget: float
    exposure: float
    max_level: int

    @property
    def ratio(self) -> float:
        return self.exposure / self.balance if self.balance > 0 else float("inf")

    @property
    def fits(self) -> bool:
        return self.exposure <= self.budget

    def to_dict(self) -> Dict[str, Any]:
        return {
            "balance": round(self.balance, 6),
            "budget_pct": self.budget_pct,
            "budget": round(self.budget, 6),
            "exposure": round(self.exposure, 6),
            "ratio": None if self.balance <= 0 else round(self.ratio, 6),
            "max_level": self.max_level,
            "fits": self.fits,
        }


def assess_bust_budget(
    balance: Optional[float],
    budget_pct: float,
    amounts: Mapping[Any, float],
    max_level: int = 3,
) -> BustBudget:
    """Compare configured sizing with the allowed fraction of the balance."""
    balance_value = max(0.0, float(balance or 0.0))
    pct = max(0.0, float(budget_pct))
    exposure = bust_exposure(amounts, max_level)
    return BustBudget(
        balance=balance_value,
        budget_pct=pct,
        budget=balance_value * pct,
        exposure=exposure,
        max_level=max(1, min(3, int(max_level))),
    )


def expected_bust_probability(win_rate: float, levels: int = 3) -> Optional[float]:
    """Assumed probability of losing ``levels`` consecutive independent trades."""
    try:
        rate = float(win_rate)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(rate) or not 0.0 <= rate <= 1.0:
        return None
    return (1.0 - rate) ** max(1, int(levels))


def observed_bust_rate(busts: int, sequences: int) -> Optional[float]:
    if sequences <= 0:
        return None
    return max(0, int(busts)) / float(sequences)


def level_break_even(payout: float) -> float:
    """Win rate at which a single binary trade has zero expected value."""
    payout = float(payout)
    if payout <= 0:
        raise ValueError("payout must be > 0")
    return 1.0 / (1.0 + payout)


def sequence_success_probability(
    win_rates: Sequence[float],
) -> Optional[float]:
    """P(at least one win) across the ladder levels, assuming independence."""
    rates = [float(rate) for rate in win_rates]
    if not rates:
        return None
    if any(not math.isfinite(rate) or not 0.0 <= rate <= 1.0 for rate in rates):
        return None
    failure = 1.0
    for rate in rates:
        failure *= 1.0 - rate
    return 1.0 - failure


def sequence_ev(
    win_rates: Sequence[float],
    amounts: Mapping[Any, float],
    payout: float,
) -> Optional[float]:
    """Expected value of one full ladder sequence in stake units.

    Every level is sized so a win returns the level-1 profit target, so the
    sequence EV is ``P_success * target - P_bust * bust_cost``.
    """
    amounts_ordered = _ordered_amounts(amounts)
    if not amounts_ordered:
        return None
    success = sequence_success_probability(win_rates)
    if success is None:
        return None
    target = amounts_ordered[0] * float(payout)
    cost = sum(amounts_ordered[: len(win_rates)])
    return success * target - (1.0 - success) * cost


def bust_cap_probability(bust_cap: float, levels: int = 3) -> Optional[float]:
    """Per-level win rate needed to keep P(bust) at or below ``bust_cap``."""
    try:
        cap = float(bust_cap)
    except (TypeError, ValueError):
        return None
    if not 0.0 < cap < 1.0 or levels < 1:
        return None
    return 1.0 - cap ** (1.0 / float(levels))


def wilson_interval(
    wins: int,
    total: int,
    z: float = 1.96,
) -> Tuple[float, float]:
    """Wilson score interval for a binomial proportion."""
    n = int(total)
    if n <= 0:
        return (float("nan"), float("nan"))
    k = max(0, min(n, int(wins)))
    phat = k / n
    denominator = 1.0 + z * z / n
    centre = (phat + z * z / (2.0 * n)) / denominator
    margin = (
        z
        * math.sqrt(phat * (1.0 - phat) / n + z * z / (4.0 * n * n))
        / denominator
    )
    return (max(0.0, centre - margin), min(1.0, centre + margin))


__all__ = [
    "BUST_LOSSES",
    "BustBudget",
    "DEFAULT_BUST_BUDGET_PCT",
    "LEVEL_KEYS",
    "assess_bust_budget",
    "bust_cap_probability",
    "bust_exposure",
    "choose_l1_for_bust_target",
    "compute_martingale_amounts",
    "expected_bust_probability",
    "level_break_even",
    "level_stake_multiplier",
    "observed_bust_rate",
    "sequence_ev",
    "sequence_success_probability",
    "wilson_interval",
]
