"""Typed errors for the IQ Option API."""

from __future__ import annotations


class IQOptionError(Exception):
    """Base class for every API error."""


class SessionError(IQOptionError):
    """Missing or rejected session credentials."""


class NotAuthenticated(SessionError):
    """The broker rejected the session token or it expired."""


class TransportError(IQOptionError):
    """The socket could not be opened, or it closed unexpectedly."""


class ProtocolError(IQOptionError):
    """A frame could not be encoded or decoded."""


class CorrelationTimeout(IQOptionError):
    """No matching response arrived before the deadline."""


class AssetClosed(IQOptionError):
    """The asset is not open for trading."""


class RoundClosed(IQOptionError):
    """The Blitz round already expired."""


class InsufficientBalance(IQOptionError):
    """The balance is below the stake."""


class PriceChanged(IQOptionError):
    """The quoted price moved outside tolerance."""


class OrderRejected(IQOptionError):
    """The broker declined the order, with a reason."""
