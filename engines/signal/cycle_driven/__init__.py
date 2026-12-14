"""Cycle-driven signal model.

The condition is a 3-7 candle streak. The phase is the seven-candle cycle. The
event is the C8 trigger (T1 extreme test, T2 failed break). The decision is
acceptance (continuation) or exhaustion (mean reversion), gated by a hard 87%
payout floor.
"""

MODEL_TYPE = "hybrid"
DURATION_POOL = "mean_reversion"
SIGNAL_ROUTE = "direct"
RISK_POLICY = "event_auction"

from .calibration import CycleDrivenCalibration
from .trigger import TriggerEngine

__all__ = [
    "DURATION_POOL",
    "MODEL_TYPE",
    "RISK_POLICY",
    "SIGNAL_ROUTE",
    "CycleDrivenCalibration",
    "TriggerEngine",
]
