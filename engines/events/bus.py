"""
Event Bus - Non-blocking pub/sub event system.

Similar to v2 telemetry but as a proper event bus with:
- Fire-and-forget publishing (non-blocking)
- Async subscribers
- Event prioritization
- Automatic cleanup
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Dict, List, Callable, Any, Optional, Set
from enum import Enum, auto
from collections import defaultdict
import logging

logger = logging.getLogger(__name__)


class EventType(Enum):
    """System event types."""
    # Signal events
    SIGNAL_TRIGGERED = auto()  # Model submitted a proposal
    SIGNAL_GENERATED = auto()  # Model produced a signal after signal gates
    SIGNAL_EMITTED = auto()    # Trade was executed
    SIGNAL_REJECTED = auto()  # Proposal not selected by arbiter

    # Trade events
    TRADE_EXECUTED = auto()
    TRADE_SETTLED = auto()
    TRADE_ERROR = auto()

    # Candle events
    CANDLE_OPENED = auto()
    CANDLE_CLOSED = auto()

    # Data stream events (published by DataEngine)
    KEY_PRICES = auto()      # Key prices with physics
    GLOBAL_CONTEXT = auto()  # Aggregated candle-close context

    # Risk events
    RISK_THRESHOLD_BREACH = auto()

    # Payout events (for asset switching)
    PAYOUT_CHANGED = auto()
    PAYOUT_DEGRADED = auto()

    # System events
    RUNNER_STARTED = auto()
    RUNNER_STOPPED = auto()
    ERROR = auto()


class EventPriority(Enum):
    """Event priority levels."""
    CRITICAL = 0   # Shutdown, errors - process immediately
    HIGH = 1       # Trades, signals - process quickly
    NORMAL = 2     # Regular updates - standard processing
    LOW = 3        # Metrics, telemetry - batch if needed


@dataclass
class Event:
    """Event container."""
    type: EventType
    payload: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=lambda: time.time())
    priority: EventPriority = EventPriority.NORMAL
    source: str = "unknown"
    asset: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert event to dictionary."""
        return {
            "type": self.type.name,
            "payload": self.payload,
            "timestamp": self.timestamp,
            "priority": self.priority.name,
            "source": self.source,
            "asset": self.asset,
        }


# Type alias for event handlers
EventHandler = Callable[[Event], Any]


class EventBus:
    """
    Non-blocking pub/sub event bus.

    Features:
    - Fire-and-forget publishing (non-blocking)
    - Multiple async subscribers per event type
    - Priority-based processing
    - Background event processing
    """

    def __init__(self, max_queue_size: int = 1000):
        self._subscribers: Dict[EventType, List[EventHandler]] = defaultdict(list)
        self._event_queue: asyncio.Queue = asyncio.Queue(maxsize=max_queue_size)
        self._running = False
        self._processor_task: Optional[asyncio.Task] = None
        self._dropped_events = 0
        self._processed_events = 0

    def subscribe(self, event_type: EventType, handler: EventHandler) -> None:
        """
        Subscribe to an event type.
        Handler can be sync or async.
        """
        self._subscribers[event_type].append(handler)
        logger.debug(f"Subscribed {handler.__name__} to {event_type.name}")

    def unsubscribe(self, event_type: EventType, handler: EventHandler) -> bool:
        """Unsubscribe a handler from an event type."""
        if event_type in self._subscribers and handler in self._subscribers[event_type]:
            self._subscribers[event_type].remove(handler)
            logger.debug(f"Unsubscribed {handler.__name__} from {event_type.name}")
            return True
        return False

    def publish(self, event: Event) -> bool:
        """
        Publish an event (fire-and-forget, non-blocking).
        Returns True if queued, False if dropped.
        """
        try:
            self._event_queue.put_nowait(event)
            return True
        except asyncio.QueueFull:
            self._dropped_events += 1
            logger.warning(f"Event queue full, dropped {event.type.name} event")
            return False

    def emit(
        self,
        event_type: EventType,
        payload: Dict[str, Any],
        priority: EventPriority = EventPriority.NORMAL,
        source: str = "unknown",
        asset: Optional[str] = None,
    ) -> bool:
        """
        Convenience method to create and publish an event.
        """
        event = Event(
            type=event_type,
            payload=payload,
            priority=priority,
            source=source,
            asset=asset,
        )
        return self.publish(event)

    async def start(self) -> None:
        """Start the event processor."""
        if self._running:
            return

        self._running = True
        self._processor_task = asyncio.create_task(self._process_events())
        logger.info("Event bus started")

    async def stop(self) -> None:
        """Stop the event processor gracefully."""
        if not self._running:
            return

        self._running = False

        # Wait for queue to drain (with timeout)
        try:
            await asyncio.wait_for(self._event_queue.join(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.warning("Event queue did not drain in time")

        # Cancel processor
        if self._processor_task:
            self._processor_task.cancel()
            try:
                await self._processor_task
            except asyncio.CancelledError:
                pass

        logger.info(f"Event bus stopped. Processed: {self._processed_events}, Dropped: {self._dropped_events}")

    async def _process_events(self) -> None:
        """Background event processor."""
        while self._running:
            try:
                # Wait for event with timeout to allow checking _running
                event = await asyncio.wait_for(self._event_queue.get(), timeout=0.1)
                try:
                    # Process event
                    await self._dispatch(event)
                    self._processed_events += 1
                finally:
                    # Always release queue.join(), even when a handler fails.
                    self._event_queue.task_done()

            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except RuntimeError as e:
                if "event loop is closed" in str(e) or "no running event loop" in str(e):
                    break
                logger.error(f"Error processing event: {e}")
            except Exception as e:
                logger.error(f"Error processing event: {e}")

    async def _dispatch(self, event: Event) -> None:
        """Dispatch event to all subscribers."""
        handlers = self._subscribers.get(event.type, [])

        if not handlers:
            return

        # Run handlers concurrently for non-blocking behavior
        tasks = []
        for handler in handlers:
            try:
                if asyncio.iscoroutinefunction(handler):
                    tasks.append(asyncio.create_task(handler(event)))
                else:
                    # Run sync handlers in executor to avoid blocking
                    loop = asyncio.get_event_loop()
                    tasks.append(loop.run_in_executor(None, handler, event))
            except Exception as e:
                logger.error(f"Error setting up handler for {event.type.name}: {e}")

        # Wait for all handlers to complete (with timeout for non-critical events)
        if tasks:
            timeout = 5.0 if event.priority == EventPriority.CRITICAL else 1.0
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning(f"Event handlers timed out for {event.type.name}")

    def get_stats(self) -> Dict[str, Any]:
        """Get event bus statistics."""
        return {
            "processed": self._processed_events,
            "dropped": self._dropped_events,
            "queued": self._event_queue.qsize(),
            "subscribers": {
                event_type.name: len(handlers)
                for event_type, handlers in self._subscribers.items()
            },
        }

    def clear_subscribers(self, event_type: Optional[EventType] = None) -> None:
        """Clear all subscribers for an event type, or all if None."""
        if event_type:
            self._subscribers[event_type].clear()
        else:
            self._subscribers.clear()


class NullEventBus:
    """
    Zero-overhead event bus for backtesting / optimization.

    - No asyncio queue — handlers called synchronously and inline.
    - No background tasks, no dropped-event warnings, no Redis.
    - Fully compatible with EventBus's subscribe/publish/emit/start/stop API.
    """

    def __init__(self) -> None:
        self._subscribers: Dict[EventType, List[EventHandler]] = defaultdict(list)

    def subscribe(self, event_type: EventType, handler: EventHandler) -> None:
        self._subscribers[event_type].append(handler)

    def unsubscribe(self, event_type: EventType, handler: EventHandler) -> bool:
        if event_type in self._subscribers and handler in self._subscribers[event_type]:
            self._subscribers[event_type].remove(handler)
            return True
        return False

    def publish(self, event: Event) -> bool:
        for handler in self._subscribers.get(event.type, []):
            try:
                if asyncio.iscoroutinefunction(handler):
                    pass  # skip async handlers in null bus — they're telemetry only
                else:
                    handler(event)
            except Exception:
                pass
        return True

    def emit(
        self,
        event_type: EventType,
        payload: Dict[str, Any],
        priority: EventPriority = EventPriority.NORMAL,
        source: str = "unknown",
        asset: Optional[str] = None,
    ) -> bool:
        event = Event(type=event_type, payload=payload, priority=priority, source=source, asset=asset)
        return self.publish(event)

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    def get_stats(self) -> Dict[str, Any]:
        return {"processed": 0, "dropped": 0, "queued": 0, "subscribers": {}}

    def clear_subscribers(self, event_type: Optional[EventType] = None) -> None:
        if event_type:
            self._subscribers[event_type].clear()
        else:
            self._subscribers.clear()


# Global event bus instance
_global_bus: Optional[EventBus] = None


def get_event_bus() -> EventBus:
    """Get or create global event bus."""
    global _global_bus
    try:
        running_loop = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None
    if (
        running_loop is not None
        and isinstance(_global_bus, EventBus)
        and _global_bus._processor_task is not None
        and _global_bus._processor_task.get_loop() is not running_loop
    ):
        _global_bus = None
    if _global_bus is None:
        _global_bus = EventBus()
    return _global_bus


def set_event_bus(bus) -> None:
    """Set global event bus (accepts EventBus or NullEventBus)."""
    global _global_bus
    _global_bus = bus


# Convenience functions for direct use
def subscribe(event_type: EventType, handler: EventHandler) -> None:
    """Subscribe to global event bus."""
    get_event_bus().subscribe(event_type, handler)


def unsubscribe(event_type: EventType, handler: EventHandler) -> bool:
    """Unsubscribe from global event bus."""
    return get_event_bus().unsubscribe(event_type, handler)


def emit(
    event_type: EventType,
    payload: Dict[str, Any],
    priority: EventPriority = EventPriority.NORMAL,
    source: str = "unknown",
    asset: Optional[str] = None,
) -> bool:
    """Emit to global event bus."""
    return get_event_bus().emit(event_type, payload, priority, source, asset)


async def start_bus() -> None:
    """Start global event bus."""
    await get_event_bus().start()


async def stop_bus() -> None:
    """Stop global event bus."""
    await get_event_bus().stop()
