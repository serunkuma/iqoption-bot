"""
Centralized Time Provider for Pocket Auto v3.

This module provides a unified API for accessing time across the system,
with clear separation between system time (local machine) and broker time
(broker server timestamp from tick data).

Usage:
    from pocket_core.utils.time_provider import TimeProvider, TimeSource
    
    # Get the singleton instance
    time_provider = TimeProvider()
    
    # Get current time (defaults to broker time, falls back to system)
    current_time = time_provider.now()
    
    # Explicitly get system or broker time
    system_time = time_provider.now(source=TimeSource.SYSTEM)
    broker_time = time_provider.now(source=TimeSource.BROKER)
    
    # Update broker time from tick data
    time_provider.update_broker_time(tick_timestamp_ms)

Categories of Time Usage:
    - Trading (broker): Trade placement, expiry, execution timing
    - Signals (broker): Signal generation, model cooldowns
    - Analytics (system): Performance metrics, session duration
    - Cadence (system): Trade rate limiting, delays
    - UI/Logs (system): Human-readable timestamps

"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from enum import Enum, auto
from typing import Optional


class TimeSource(Enum):
    """Time source types."""
    SYSTEM = auto()
    BROKER = auto()
    AUTO = auto()  # Prefer broker, fallback to system


class TimeProvider:
    """
    Centralized provider for system and broker time.
    
    This class provides a unified API to access both system time (local machine)
    and broker time (from price tick timestamps). It handles fallback logic
    automatically and ensures consistent time usage across the codebase.
    
    The provider is designed as a singleton - use get_instance() or the
    module-level convenience functions.
    
    Attributes:
        _broker_timestamp_ms: Last known broker timestamp in milliseconds
        _broker_time_offset: Offset between broker and system time (broker - system)
        _last_broker_update: System time when broker time was last updated
        _broker_staleness_threshold: Seconds before broker time is considered stale
    """
    
    _instance: Optional[TimeProvider] = None
    
    def __new__(cls) -> TimeProvider:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self) -> None:
        if self._initialized:
            return
        
        self._broker_timestamp_ms: Optional[int] = None
        self._broker_time_offset: float = 0.0
        self._last_broker_update: float = 0.0
        self._broker_staleness_threshold: float = 5.0  # 5 seconds
        self._offset_locked: bool = False  # Once computed, never changes
        self._initialized = True
    
    @classmethod
    def get_instance(cls) -> TimeProvider:
        """Get the singleton TimeProvider instance."""
        return cls()
    
    def now(self, source: TimeSource = TimeSource.AUTO) -> float:
        """
        Get current time in seconds since epoch.
        
        Args:
            source: Which time source to use. Defaults to AUTO which
                   prefers broker time but falls back to system time
                   if broker time is unavailable or stale.
        
        Returns:
            Current timestamp in seconds (float)
        
        Examples:
            >>> provider = TimeProvider()
            >>> provider.now()  # Auto-select (broker preferred)
            1715331145.123
            >>> provider.now(TimeSource.SYSTEM)  # Force system time
            1715331145.125
            >>> provider.now(TimeSource.BROKER)  # Force broker time (or 0 if unavailable)
            1715331145.100
        """
        if source == TimeSource.SYSTEM:
            return time.time()
        
        if source == TimeSource.BROKER:
            return self._get_broker_time()
        
        # AUTO: prefer broker, fallback to system
        broker_time = self._get_broker_time()
        if broker_time > 0:
            return broker_time
        return time.time()
    
    def now_ms(self, source: TimeSource = TimeSource.AUTO) -> int:
        """
        Get current time in milliseconds since epoch.
        
        Args:
            source: Which time source to use
        
        Returns:
            Current timestamp in milliseconds (int)
        """
        return int(self.now(source) * 1000)
    
    def _get_broker_time(self) -> float:
        """Get broker time in seconds, or 0 if unavailable/stale."""
        if self._broker_timestamp_ms is None:
            return 0.0
        
        # Check if broker time is stale
        system_now = time.time()
        time_since_update = system_now - self._last_broker_update
        
        if time_since_update > self._broker_staleness_threshold:
            return 0.0
        
        # Calculate current broker time based on elapsed system time
        # This avoids drift from the last tick timestamp
        elapsed_since_tick = time_since_update
        return (self._broker_timestamp_ms / 1000.0) + elapsed_since_tick
    
    def update_broker_time(self, timestamp_ms: int) -> None:
        """
        Update broker time from tick data.
        
        Call this method whenever a new tick is received from the broker
        to keep the broker time synchronized.
        
        Args:
            timestamp_ms: Broker timestamp in milliseconds from tick data
        
        Example:
            >>> provider = TimeProvider()
            >>> # In tick callback
            >>> provider.update_broker_time(tick.timestamp_ms)
        """
        if timestamp_ms <= 0:
            return
        
        self._broker_timestamp_ms = timestamp_ms
        self._last_broker_update = time.time()
        
        # Calculate offset between broker and system time ONLY ONCE at startup
        # Time delta between system and broker clocks is constant (doesn't drift)
        if not self._offset_locked:
            system_now_ms = int(time.time() * 1000)
            self._broker_time_offset = (timestamp_ms - system_now_ms) / 1000.0
            self._offset_locked = True
    
    def get_offset(self) -> float:
        """
        Get the current offset between broker and system time.
        
        Returns:
            Offset in seconds (broker_time - system_time).
            Positive means broker time is ahead of system time.
            Returns 0 if broker time is unavailable.
        """
        return self._broker_time_offset
    
    def get_broker_time_from_system(self, system_time: Optional[float] = None) -> float:
        """
        Convert system time to estimated broker time using locked offset.
        
        This is used when broker timestamp is missing from tick data,
        but we need a broker-aligned timestamp.
        
        Args:
            system_time: System timestamp in seconds. Defaults to current system time.
        
        Returns:
            Estimated broker timestamp in seconds
        """
        if system_time is None:
            system_time = time.time()
        return system_time + self._broker_time_offset
    
    def get_system_time_from_broker(self, broker_timestamp_ms: int) -> float:
        """
        Convert broker timestamp to system time using locked offset.
        
        Args:
            broker_timestamp_ms: Broker timestamp in milliseconds
        
        Returns:
            System timestamp in seconds
        """
        broker_ts_sec = broker_timestamp_ms / 1000.0
        return broker_ts_sec - self._broker_time_offset
    
    def is_broker_time_available(self) -> bool:
        """
        Check if broker time is currently available and not stale.
        
        Returns:
            True if broker time can be used, False otherwise
        """
        return self._get_broker_time() > 0
    
    def get_source(self) -> TimeSource:
        """
        Get which time source would be used for AUTO mode.
        
        Returns:
            TimeSource.BROKER if broker time is available, else TimeSource.SYSTEM
        """
        if self.is_broker_time_available():
            return TimeSource.BROKER
        return TimeSource.SYSTEM
    
    def format_duration(self, start_time: float, end_time: Optional[float] = None) -> float:
        """
        Calculate duration between two timestamps using consistent time source.
        
        Args:
            start_time: Start timestamp in seconds
            end_time: End timestamp in seconds (defaults to now)
        
        Returns:
            Duration in seconds
        """
        if end_time is None:
            end_time = self.now(TimeSource.SYSTEM)  # Use system for durations
        return end_time - start_time
    
    def reset(self) -> None:
        """Reset broker time state. Call when disconnecting or switching assets."""
        self._broker_timestamp_ms = None
        self._broker_time_offset = 0.0
        self._last_broker_update = 0.0
        self._offset_locked = False  # Will recompute on next tick

    def format_timestamp(self, timestamp: float, fmt: str = "%H:%M:%S") -> str:
        """
        Format a timestamp to human-readable string.

        Args:
            timestamp: Unix timestamp in seconds
            fmt: strftime format string (default: "%H:%M:%S")

        Returns:
            Formatted timestamp string
        """
        from datetime import datetime
        return datetime.fromtimestamp(timestamp).strftime(fmt)

    def elapsed_since(self, start_time: float, use_system: bool = True) -> float:
        """
        Calculate elapsed time since start_time.

        Args:
            start_time: Start timestamp in seconds
            use_system: If True, use system time for end time; if False, use same source as start

        Returns:
            Elapsed time in seconds
        """
        source = TimeSource.SYSTEM if use_system else self.get_source()
        return self.now(source) - start_time


# Module-level convenience functions for common use cases

def now(source: TimeSource = TimeSource.AUTO) -> float:
    """Get current time (convenience function)."""
    return TimeProvider.get_instance().now(source)


def now_ms(source: TimeSource = TimeSource.AUTO) -> int:
    """Get current time in milliseconds (convenience function)."""
    return TimeProvider.get_instance().now_ms(source)


def system_now() -> float:
    """Get system time in seconds (convenience function)."""
    return TimeProvider.get_instance().now(TimeSource.SYSTEM)


def broker_now() -> float:
    """Get broker time in seconds, or 0 if unavailable (convenience function)."""
    return TimeProvider.get_instance().now(TimeSource.BROKER)


def update_broker_time(timestamp_ms: int) -> None:
    """Update broker time from tick (convenience function)."""
    TimeProvider.get_instance().update_broker_time(timestamp_ms)


def is_broker_time_available() -> bool:
    """Check if broker time is available (convenience function)."""
    return TimeProvider.get_instance().is_broker_time_available()


def get_offset() -> float:
    """Get broker-system time offset (convenience function)."""
    return TimeProvider.get_instance().get_offset()


def format_timestamp(timestamp: float, fmt: str = "%H:%M:%S") -> str:
    """Format timestamp to human-readable string (convenience function)."""
    return TimeProvider.get_instance().format_timestamp(timestamp, fmt)


def elapsed_since(start_time: float, use_system: bool = True) -> float:
    """Calculate elapsed time since start_time (convenience function)."""
    return TimeProvider.get_instance().elapsed_since(start_time, use_system)


# Functions migrated from time_utils (now deprecated)

def now_utc() -> datetime:
    """Get current UTC datetime."""
    return datetime.now(timezone.utc)


def now_local() -> datetime:
    """Get current local datetime."""
    return datetime.now()


def epoch_to_iso(epoch: Optional[float] = None) -> str:
    """Convert epoch timestamp to ISO format."""
    if epoch is None:
        epoch = time.time()
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def epoch_to_local_iso(epoch: Optional[float] = None) -> str:
    """Convert epoch timestamp to local ISO format."""
    if epoch is None:
        epoch = time.time()
    return datetime.fromtimestamp(epoch).isoformat()


def format_duration(seconds: float) -> str:
    """Format duration in human-readable format."""
    if seconds < 60:
        return f"{seconds:.1f}s"
    elif seconds < 3600:
        minutes = int(seconds / 60)
        secs = int(seconds % 60)
        return f"{minutes}m{secs:02d}s"
    else:
        hours = int(seconds / 3600)
        minutes = int((seconds % 3600) / 60)
        return f"{hours}h{minutes:02d}m"


def align_to_minute_boundary(timestamp: float, offset_seconds: float = 1.0) -> float:
    """Align timestamp to next minute boundary with offset."""
    from datetime import timedelta
    dt = datetime.fromtimestamp(timestamp)
    next_minute = dt.replace(second=0, microsecond=0)
    if dt.second > 0 or dt.microsecond > 0:
        next_minute += timedelta(minutes=1)
    return next_minute.timestamp() + offset_seconds
