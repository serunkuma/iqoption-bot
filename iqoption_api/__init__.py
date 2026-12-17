"""IQ Option API: place Blitz orders through the Chrome extension.

The extension already speaks the broker protocol; this package drives it. Every
frame shape here comes from a captured trade, not from a guess.

Modules: ``transport`` (bridge), ``ticks`` (tick subscriptions), ``protocol``
(frames), ``client`` (facade), ``inspect`` (read a frame log), ``models``,
``orders``, ``session``, ``journal``.

The package reference, including every verified frame shape, is in
``iqoption_api/README.md``.
"""

from __future__ import annotations

from . import inspect, protocol, ticks
from .client import IQClient
from .errors import (
    BalanceMismatch,
    CapExceeded,
    IQOptionError,
    KillSwitch,
    NoBalance,
    NoPayout,
    NoPrice,
    NotConnected,
    NotDemo,
    PayoutBelowFloor,
    PortInUse,
    PositionUnreadable,
    Rejected,
    Timeout,
    UnresolvedAsset,
)
from .models import Balance, Order, Position, Settlement
from .orders import OrderLimits
from .ticks import AssetResolver, TickEvent, TickFeed, TickSubscription

__all__ = [
    "AssetResolver",
    "Balance",
    "BalanceMismatch",
    "CapExceeded",
    "IQClient",
    "IQOptionError",
    "KillSwitch",
    "NoBalance",
    "NoPayout",
    "NoPrice",
    "NotConnected",
    "NotDemo",
    "Order",
    "OrderLimits",
    "PayoutBelowFloor",
    "PortInUse",
    "Position",
    "PositionUnreadable",
    "Rejected",
    "Settlement",
    "TickEvent",
    "TickFeed",
    "TickSubscription",
    "Timeout",
    "UnresolvedAsset",
    "inspect",
    "protocol",
    "ticks",
]

__version__ = "0.1.0"
