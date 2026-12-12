"""Event-driven signal contracts and components."""

MODEL_TYPE = "hybrid"
DURATION_POOL = "mean_reversion"
SIGNAL_ROUTE = "direct"
RISK_POLICY = "event_auction"

from .decision import (
    CalibrationCurve,
    DecisionSettings,
    EventDecision,
    EvidenceCaps,
    WeightedDecisionEngine,
)
from .event_detector import EventDetector, EventDetectorConfig
from .feature_schema import (
    EVENT_TYPES,
    FEATURE_NAMES,
    FEATURE_SCHEMA_VERSION,
    EventSnapshot,
    READINGS_BY_EVENT,
)
from .calibration import EventDrivenCalibration
from .trigger import TriggerEngine

__all__ = [
    "CalibrationCurve",
    "DURATION_POOL",
    "DecisionSettings",
    "EVENT_TYPES",
    "EventDecision",
    "EventDetector",
    "EventDetectorConfig",
    "EventDrivenCalibration",
    "EventSnapshot",
    "EvidenceCaps",
    "FEATURE_NAMES",
    "FEATURE_SCHEMA_VERSION",
    "MODEL_TYPE",
    "READINGS_BY_EVENT",
    "SIGNAL_ROUTE",
    "TriggerEngine",
    "WeightedDecisionEngine",
]
