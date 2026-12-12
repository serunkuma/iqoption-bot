"""IQ Option API: a private broker-protocol layer.

The package is not installable and not published. It exists so broker history and
order placement live behind one boundary.

Rules:

* It never imports ``pocket_core`` or ``engines``.
* It never imports Selenium at module scope.
* Every wire behaviour it implements is backed by a captured fixture.
"""

from __future__ import annotations

from .errors import (
    AssetClosed,
    CorrelationTimeout,
    IQOptionError,
    InsufficientBalance,
    NotAuthenticated,
    OrderRejected,
    PriceChanged,
    ProtocolError,
    RoundClosed,
    SessionError,
    TransportError,
)
from .session import Session, load_ssid, mask

__all__ = [
    "AssetClosed",
    "CorrelationTimeout",
    "IQOptionError",
    "InsufficientBalance",
    "NotAuthenticated",
    "OrderRejected",
    "PriceChanged",
    "ProtocolError",
    "RoundClosed",
    "Session",
    "SessionError",
    "TransportError",
    "load_ssid",
    "mask",
]

__version__ = "0.1.0"
