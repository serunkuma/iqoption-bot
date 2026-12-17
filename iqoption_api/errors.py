"""Typed errors for the IQ Option API."""

from __future__ import annotations


class IQOptionError(Exception):
    """Base class for every API error."""


class NotConnected(IQOptionError):
    """The Chrome extension bridge is not connected."""


class PortInUse(IQOptionError):
    """The local bridge port is already bound or unavailable."""


class NoPrice(IQOptionError):
    """No recent tick price is available for the asset."""


class UnresolvedAsset(IQOptionError):
    """The requested symbol is not in the asset catalogue."""


class NoPayout(IQOptionError):
    """The broker did not quote a payout for the asset."""


class NoBalance(IQOptionError):
    """No usable account balance was found."""


class PositionUnreadable(IQOptionError):
    """The broker returned positions, but none could be parsed."""


class NotDemo(IQOptionError):
    """The requested balance is not a demo balance."""


class BalanceMismatch(IQOptionError):
    """A pinned balance id exists but its account type is not the expected one."""


class Rejected(IQOptionError):
    """The broker declined the order."""


class PayoutBelowFloor(IQOptionError):
    """The quoted payout is below the configured floor; no order was sent."""


class Timeout(IQOptionError):
    """No matching frame arrived before the deadline."""


class CapExceeded(IQOptionError):
    """A safety limit blocked the order."""


class KillSwitch(IQOptionError):
    """The kill-switch file exists; no order may be sent."""
