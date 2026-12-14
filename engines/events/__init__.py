"""Events: the in-process pub/sub bus used by the Data Engine.

Absorbed from the donor project; see ``docs/reference/DONOR_ABSORPTION.md``.
"""

from .bus import (
    Event,
    EventBus,
    EventPriority,
    EventType,
    emit,
    get_event_bus,
    set_event_bus,
    start_bus,
    stop_bus,
    subscribe,
    unsubscribe,
)

__all__ = [
    "Event",
    "EventBus",
    "EventPriority",
    "EventType",
    "emit",
    "get_event_bus",
    "set_event_bus",
    "start_bus",
    "stop_bus",
    "subscribe",
    "unsubscribe",
]
