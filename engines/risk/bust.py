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
DEFAULT_PAYOUT_RATE = 0.86
DEFAULT_LEVELS = 3
ROUNDING_DOLLAR = "dollar"
ROUNDING_CENT = "cent"
DEFAULT_BUST_BUDGET_PCT = 0.10
#: Default ladder depth; the runtime can use any configured max_level.
BUST_LOSSES = DEFAULT_LEVELS


def _round_up(value: float, rounding: str) -> float:
    if rounding not in (ROUNDING_DOLLAR, ROUNDING_CENT):
        raise ValueError(f"unknown martingale rounding {rounding!r}")
    unit = 1.0 if rounding == ROUNDING_DOLLAR else 0.01
    # The tiny epsilon avoids 3.0000000000000004 style floating drift.
    rounded = math.ceil((value / unit) - 1e-9) * unit
    return round(float(rounded), 6)


def compute_martingale_amounts(
    base: float,
    payout: float = DEFAULT_PAYOUT_RATE,
    *,
    levels: int = DEFAULT_LEVELS,
    rounding: str = ROUNDING_DOLLAR,
) -> Dict[str, float]:
    """Derive an N-level recovery ladder from a base stake and payout rate.

    ``profit_target = base * payout``
    ``L_n = round_up((sum(L_1 .. L_{n-1}) + profit_target) / payout)``

    With ``rounding='dollar'`` the original whole-currency ceiling is kept.
    With ``rounding='cent'`` the ladder rounds up to cents, which recovers the
    target more tightly but requires the broker to accept fractional stakes.
    """
    try:
        base_value = float(base)
        payout_value = float(payout)
        levels_value = int(levels)
    except (TypeError, ValueError) as exc:
        raise ValueError("base, payout, and levels must be numeric") from exc
    if not math.isfinite(base_value) or base_value <= 0:
        raise ValueError("base must be > 0")
    if not math.isfinite(payout_value) or payout_value <= 0:
        raise ValueError("payout must be > 0")
    if levels_value < 1:
        raise ValueError("levels must be >= 1")
    if rounding not in (ROUNDING_DOLLAR, ROUNDING_CENT):
        raise ValueError(f"unknown martingale rounding {rounding!r}")
    profit_target = base_value * payout_value
    amounts: Dict[str, float] = {"level_1": float(base_value)}
    cumulative_loss = float(base_value)
    for level in range(2, levels_value + 1):
        required = (cumulative_loss + profit_target) / payout_value
        stake = _round_up(required, rounding)
        amounts[f"level_{level}"] = float(stake)
        cumulative_loss += stake
    return amounts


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


def choose_l1_for_bust_target(
    bust_target: float,
    payout: float = DEFAULT_PAYOUT_RATE,
    *,
    levels: int = DEFAULT_LEVELS,
    rounding: str = ROUNDING_DOLLAR,
) -> float:
    """Largest whole-currency L1 whose full ladder fits the bust target."""
    if bust_target <= 0:
        raise ValueError("bust_target must be > 0")
    safe_l1 = 1.0
    upper = max(1, int(math.floor(bust_target)))
    for candidate in range(1, upper + 1):
        amounts = compute_martingale_amounts(
            float(candidate), payout, levels=levels, rounding=rounding
        )
        if bust_exposure(amounts) <= bust_target:
            safe_l1 = float(candidate)
        else:
            break
    return safe_l1


def _level_number(key: Any) -> Optional[int]:
    if isinstance(key, bool):
        return None
    if isinstance(key, int):
        return key if key >= 1 else None
    text = str(key).strip()
    if text.startswith("level_"):
        text = text[6:]
    try:
        number = int(text)
    except (TypeError, ValueError):
        return None
    return number if number >= 1 else None


def _ordered_amounts(
    amounts: Mapping[Any, float],
    max_level: Optional[int] = None,
) -> list:
    keyed = []
    for key, value in amounts.items():
        level = _level_number(key)
        if level is None:
            continue
        keyed.append((level, float(value)))
    if keyed:
        keyed.sort(key=lambda item: item[0])
        values = [value for _, value in keyed]
    else:
        values = [float(value) for value in amounts.values()]
    if max_level is not None:
        values = values[: max(1, int(max_level))]
    return values


def bust_exposure(
    amounts: Mapping[Any, float],
    max_level: Optional[int] = None,
) -> float:
    """Total stake lost by a full bust, over all levels or up to max_level."""
    values = _ordered_amounts(amounts, max_level)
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
    max_level: Optional[int] = None,
) -> BustBudget:
    """Compare configured sizing with the allowed fraction of the balance."""
    balance_value = max(0.0, float(balance or 0.0))
    pct = max(0.0, float(budget_pct))
    exposure = bust_exposure(amounts, max_level)
    effective_levels = (
        max_level if max_level is not None else len(_ordered_amounts(amounts))
    )
    return BustBudget(
        balance=balance_value,
        budget_pct=pct,
        budget=balance_value * pct,
        exposure=exposure,
        max_level=max(1, int(effective_levels)),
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
    "DEFAULT_LEVELS",
    "DEFAULT_PAYOUT_RATE",
    "LEVEL_KEYS",
    "ROUNDING_CENT",
    "ROUNDING_DOLLAR",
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
