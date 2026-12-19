"""Decision heads for Signal Engine v6."""

from .manual import ManualHead
from .trained import TrainedHead

__all__ = ["ManualHead", "TrainedHead"]
