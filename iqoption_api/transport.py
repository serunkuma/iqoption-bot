"""Bridge to the Chrome extension: receive frames, send frames.

The extension forwards every WebSocket frame in both directions to this local
server, and accepts commands back. That is the whole transport: no broker
credentials, no TLS handshake, no second session.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional

import websockets

from . import protocol

LOGGER = logging.getLogger("iqoption_api.transport")

CAPTURE_SOURCE = "IQ_CAPTURE"
COMMAND_SOURCE = "IQ_COMMAND"
ACK_SOURCE = "IQ_ACK"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766

#: How many recent frames to keep in memory for lookups.
FRAME_MEMORY = 20_000

POLL_SECONDS = 0.05


def payload_dict(envelope: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The decoded broker frame inside one capture envelope, or ``None``."""

    payload = envelope.get("payload")
    if not isinstance(payload, str):
        return None
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


@dataclass
class ExtensionBridge:
    """Local server that talks to the extension."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    sink: Optional[Callable[[Mapping[str, Any]], None]] = None
    clients: set = field(default_factory=set, repr=False)
    frames: deque = field(default_factory=lambda: deque(maxlen=FRAME_MEMORY), repr=False)
    acks: int = 0
    _seq: int = 0
    #: Every frame consumer. The bridge has one stream and many readers: the
    #: frame log, the history writer, and any number of tick subscriptions.
    sinks: list = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        if self.sink is not None and self.sink not in self.sinks:
            self.sinks.append(self.sink)

    def add_sink(self, sink: Callable[[Mapping[str, Any]], None]) -> None:
        """Attach one frame consumer; it is called for every captured frame."""

        if sink not in self.sinks:
            self.sinks.append(sink)

    def remove_sink(self, sink: Callable[[Mapping[str, Any]], None]) -> None:
        if sink in self.sinks:
            self.sinks.remove(sink)

    async def serve(self, *, stop: Optional[asyncio.Event] = None) -> None:
        async def handler(websocket: Any) -> None:
            self.clients.add(websocket)
            LOGGER.info("extension connected (%d)", len(self.clients))
            try:
                async for raw in websocket:
                    self._handle(raw)
            except websockets.ConnectionClosed:
                pass
            finally:
                self.clients.discard(websocket)
                LOGGER.info("extension disconnected (%d)", len(self.clients))

        async with websockets.serve(
            handler,
            self.host,
            self.port,
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
        ):
            LOGGER.info("listening on ws://%s:%d", self.host, self.port)
            if stop is None:
                await asyncio.Future()
            else:
                await stop.wait()

    def _handle(self, raw: Any) -> None:
        try:
            envelope = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(envelope, dict):
            return

        source = envelope.get("source")
        if source == ACK_SOURCE:
            self.acks += 1
            LOGGER.info("ack: %s ok=%s", envelope.get("action"), envelope.get("ok"))
            return
        if source != CAPTURE_SOURCE:
            return

        for sink in tuple(self.sinks):
            try:
                sink(envelope)
            except Exception:
                LOGGER.exception("frame sink failed")

        data = payload_dict(envelope)
        if data is None:
            return
        self._seq += 1
        self.frames.append(
            (self._seq, str(envelope.get("direction", "?")), data, time.time())
        )

    async def send_all(self, message: Mapping[str, Any]) -> int:
        payload = json.dumps(message, ensure_ascii=False)
        sent = 0
        for websocket in list(self.clients):
            try:
                await websocket.send(payload)
                sent += 1
            except Exception:
                self.clients.discard(websocket)
        return sent

    async def send_frame(self, frame: Mapping[str, Any]) -> int:
        return await self.send_all(
            {"source": COMMAND_SOURCE, "action": "send", "frame": frame, "id": 1}
        )

    def cursor(self) -> int:
        """Current position in the frame stream, for ``wait_for(since=…)``."""

        return self._seq

    def clear(self) -> None:
        """Drop remembered frames.

        The extension replays its queue on connect, so the first frames after a
        connection can be seconds old. Clearing them keeps clock and price
        lookups honest.
        """

        self.frames.clear()

    def since(self, cursor: int) -> Iterable[tuple[str, dict[str, Any]]]:
        for seq, direction, data, _recv in self.frames:
            if seq > cursor:
                yield direction, data

    def parsed_frames(self) -> list[tuple[str, dict[str, Any]]]:
        """Every remembered frame as ``(direction, payload)``."""

        return [(direction, data) for _seq, direction, data, _recv in self.frames]

    def time_sync_samples(self) -> list[tuple[int, float]]:
        """``(server_ms, received_at_seconds)`` for every remembered ``timeSync``."""

        samples: list[tuple[int, float]] = []
        for _seq, direction, data, recv in self.frames:
            if direction != "in":
                continue
            server_ms = protocol.parse_time_sync(data)
            if server_ms is not None:
                samples.append((server_ms, recv))
        return samples

    async def wait_for_client(self, timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if self.clients:
                return True
            await asyncio.sleep(POLL_SECONDS)
        return False

    async def wait_for(
        self,
        predicate: Callable[[str, Mapping[str, Any]], bool],
        *,
        timeout: float,
        since: Optional[int] = None,
    ) -> Optional[dict[str, Any]]:
        """Return the first frame after ``since`` that satisfies ``predicate``."""

        start = self.cursor() if since is None else since
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            for direction, data in self.since(start):
                if predicate(direction, data):
                    return data
            if loop.time() >= deadline:
                return None
            await asyncio.sleep(POLL_SECONDS)

    def last_price(
        self, active_id: int, *, max_age: Optional[float] = None
    ) -> Optional[float]:
        """Newest close for ``active_id``.

        ``max_age`` rejects a price older than that many seconds, so a closed
        chart cannot supply a stale reference price.
        """

        for _seq, direction, data, recv in reversed(self.frames):
            if direction != "in":
                continue
            parsed = protocol.parse_last_price(data)
            if parsed is None or parsed[0] != int(active_id):
                continue
            if max_age is not None and time.time() - recv > max_age:
                return None
            return parsed[1]
        return None
