"""Research helpers for reconstructing recorded signals and trades.

The modules here are read-only analysis code. They never open the bridge,
contact the broker, or mutate a run directory.
"""

from __future__ import annotations

__all__ = ["trade_reconstruction"]
