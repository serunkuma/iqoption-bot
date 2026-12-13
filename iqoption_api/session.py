"""Balance discovery and demo/real selection."""

from __future__ import annotations

from typing import Iterable

from .errors import NoBalance, NotDemo
from .models import Balance


def merge_balances(found: Iterable[Balance]) -> list[Balance]:
    """Merge the two ``balance-changed`` shapes by balance id.

    One shape carries the amount, the other carries the type. The merged entry
    keeps both.
    """

    merged: dict[int, Balance] = {}
    for balance in found:
        existing = merged.get(balance.id)
        if existing is None:
            merged[balance.id] = balance
            continue
        merged[balance.id] = Balance(
            id=balance.id,
            amount=balance.amount or existing.amount,
            currency=balance.currency or existing.currency,
            type=balance.type if balance.type is not None else existing.type,
        )
    return list(merged.values())


def select_balance(balances: Iterable[Balance], *, demo: bool = True) -> Balance:
    """Pick the demo (type 4) or a non-demo balance."""

    candidates = list(balances)
    if not candidates:
        raise NoBalance("no balance frames seen; is the page logged in?")

    if demo:
        demo_balances = [balance for balance in candidates if balance.is_demo]
        if not demo_balances:
            seen = ", ".join(balance.describe() for balance in candidates)
            raise NotDemo(
                "no demo balance (type 4) found; refusing to trade. "
                f"Seen: {seen}"
            )
        return demo_balances[0]

    real = [balance for balance in candidates if not balance.is_demo]
    if not real:
        raise NoBalance("no non-demo balance found")
    return real[0]
