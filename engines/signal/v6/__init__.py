"""Shared Signal Engine v6.

One engine orchestration layer with playbook adapters and static decision
heads. The v4 price-only playbook is the first adapter/manual head; a native
v6 trained package head consumes v4 candidate features.
"""

from .contracts import (
    SIGNAL_V6_ENGINE,
    SIGNAL_V6_MODES,
    TRAINED_FEATURE_SCHEMA_VERSION,
    TRAINED_PACKAGE_FORMAT,
    TRAINED_PACKAGE_SCHEMA_VERSION,
)
from .engine import SignalEngineV6

__all__ = [
    "SIGNAL_V6_ENGINE",
    "SIGNAL_V6_MODES",
    "TRAINED_FEATURE_SCHEMA_VERSION",
    "TRAINED_PACKAGE_FORMAT",
    "TRAINED_PACKAGE_SCHEMA_VERSION",
    "SignalEngineV6",
]
