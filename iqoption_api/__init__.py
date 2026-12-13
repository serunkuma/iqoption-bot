"""IQ Option API: place Blitz orders through the Chrome extension.

The extension already speaks the broker protocol; this package drives it. Every
frame shape here comes from a captured trade, not from a guess.

Modules: ``transport`` (bridge), ``protocol`` (frames), ``client`` (facade),
``inspect`` (read a frame log), ``models``, ``orders``, ``session``, ``journal``.

The package reference, including every verified frame shape, is in
``iqoption_api/README.md``.
"""

from __future__ import annotations

from . import inspect, protocol
from .client import IQClient
from .errors import (
    CapExceeded,
    IQOptionError,
    KillSwitch,
    NoBalance,
    NoPayout,
    NoPrice,
    NotConnected,
    NotDemo,
    Rejected,
    Timeout,
)
from .models import Balance, Order, Position, Settlement
from .orders import OrderLimits

__all__ = [
    "Balance",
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
    "Position",
    "Rejected",
    "Settlement",
    "Timeout",
    "inspect",
    "protocol",
]

__version__ = "0.1.0"
