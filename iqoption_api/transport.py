"""Bridge to the Chrome extension: receive frames, send frames.

The extension forwards every WebSocket frame in both directions to this local
server, and accepts commands back. That is the whole transport: no broker
credentials, no TLS handshake, no second session.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import socket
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
STATUS_SOURCE = "IQ_STATUS"
SYSTEM_STATUS_SOURCE = "IQ_SYSTEM_STATUS"
CONTROL_SOURCE = "IQ_CONTROL"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766

#: How many recent frames to keep in memory for lookups.
FRAME_MEMORY = 20_000

POLL_SECONDS = 0.05


def ensure_port_available(host: str, port: int) -> None:
    """Raise ``PortInUse`` immediately if the local bridge port cannot bind."""
    from .errors import PortInUse

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((str(host), int(port)))
    except OSError as exc:
        in_use = getattr(exc, "errno", None) in {
            errno.EADDRINUSE,
            getattr(errno, "WSAEADDRINUSE", 10048),
            getattr(errno, "WSAEACCES", 10013),
        } or "address already in use" in str(exc).lower() or "only one usage" in str(exc).lower()
        detail = (
            "already in use by another runner or process"
            if in_use
            else "unavailable"
        )
        raise PortInUse(
            f"bridge port {int(port)} on {host} is {detail} ({exc}). "
            "Stop the existing runner or choose another account/port."
        ) from exc
    finally:
        probe.close()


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
    """Local server that talks to the extension.

    One stream, many readers. Every frame from every open IQ tab arrives here,
    and a *command* goes back to exactly one of them: broadcasting a frame would
    inject it into every open chart, and an ``open-option`` sent twice can
    produce two orders.
    """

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
    #: Stable id per connected extension client (one per open IQ tab).
    client_ids: dict = field(default_factory=dict, repr=False)
    #: Last frame/status time per connected client, for stale-client recovery.
    client_last_frame: dict = field(default_factory=dict, repr=False)
    client_status: dict = field(default_factory=dict, repr=False)
    #: Recent command acknowledgements, for verifying reload requests.
    ack_history: deque = field(default_factory=lambda: deque(maxlen=100), repr=False)
    last_ack: Optional[dict] = None
    #: ``active_id`` -> the client id whose chart last streamed that asset.
    #: A tab only pushes ``candle-generated`` for the chart it has open, so this
    #: is also the tab that can quote and place an order for that asset.
    owner_of: dict = field(default_factory=dict, repr=False)
    #: ``active_id`` -> {client_id: last_seen}. More than one open tab can
    #: stream the same asset; tick subscriptions dedupe those repeated frames.
    active_clients: dict = field(default_factory=dict, repr=False)
    _multi_client_warned: dict = field(default_factory=dict, repr=False)
    _client_seq: int = 0
    #: Latest control request from the extension (for example ``stop``).
    control_requested: Optional[str] = None
    #: Last logged page-socket state and stale warning per extension client.
    _page_socket_previous: dict = field(default_factory=dict, repr=False)
    _page_stale_warned: dict = field(default_factory=dict, repr=False)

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

    def take_control(self) -> Optional[str]:
        """Return and clear the latest extension control action."""
        action, self.control_requested = self.control_requested, None
        return action

    async def serve(self, *, stop: Optional[asyncio.Event] = None) -> None:
        async def handler(websocket: Any) -> None:
            self._client_seq += 1
            client_id = self._client_seq
            self.clients.add(websocket)
            self.client_ids[websocket] = client_id
            self.client_last_frame[client_id] = time.time()
            LOGGER.info("extension connected (client=%d, %d total)", client_id, len(self.clients))
            try:
                async for raw in websocket:
                    self._handle(raw, client_id=client_id)
            except websockets.ConnectionClosed:
                pass
            finally:
                self.clients.discard(websocket)
                self.client_ids.pop(websocket, None)
                self.client_last_frame.pop(client_id, None)
                self.client_status.pop(client_id, None)
                self._page_socket_previous.pop(client_id, None)
                self._page_stale_warned.pop(client_id, None)
                for active_id, clients in list(self.active_clients.items()):
                    clients.pop(client_id, None)
                    if not clients:
                        self.active_clients.pop(active_id, None)
                        if self.owner_of.get(active_id) == client_id:
                            self.owner_of.pop(active_id, None)
                        continue
                    if self.owner_of.get(active_id) == client_id:
                        connected = set(self.client_ids.values())
                        available = {
                            cid: seen
                            for cid, seen in clients.items()
                            if cid in connected
                        }
                        if available:
                            self.owner_of[active_id] = max(
                                available, key=lambda cid: available[cid]
                            )
                        else:
                            self.owner_of.pop(active_id, None)
                for active_id, owner in list(self.owner_of.items()):
                    if owner == client_id:
                        self.owner_of.pop(active_id, None)
                LOGGER.info(
                    "extension disconnected (client=%d, %d total)",
                    client_id,
                    len(self.clients),
                )

        async with websockets.serve(
            handler,
            self.host,
            self.port,
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
        ):
            LOGGER.info("listening on ws://%s:%d", self.host, self.port)
            try:
                if stop is None:
                    await asyncio.Future()
                else:
                    await stop.wait()
            finally:
                for websocket in list(self.clients):
                    try:
                        await websocket.close()
                    except Exception:
                        pass

    def _handle(self, raw: Any, *, client_id: Optional[int] = None) -> None:
        try:
            envelope = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(envelope, dict):
            return

        source = envelope.get("source")
        if client_id is not None:
            self.client_last_frame[client_id] = time.time()
        if source == ACK_SOURCE:
            self.acks += 1
            ack = {
                "action": envelope.get("action"),
                "ok": bool(envelope.get("ok")),
                "id": envelope.get("id"),
                "at": time.time(),
                "client_id": client_id,
            }
            self.last_ack = ack
            self.ack_history.append(ack)
            LOGGER.info("ack: %s ok=%s", envelope.get("action"), envelope.get("ok"))
            return
        if source == STATUS_SOURCE:
            if client_id is not None:
                socket_state = str(envelope.get("socket", "unknown"))
                age_ms = envelope.get("last_message_age_ms")
                previous_socket = self._page_socket_previous.get(client_id)
                if previous_socket is not None and previous_socket != socket_state:
                    LOGGER.info(
                        "page socket client=%s %s -> %s (last_message_age_ms=%s visibility=%s)",
                        client_id,
                        previous_socket,
                        socket_state,
                        age_ms,
                        envelope.get("visibility", "unknown"),
                    )
                self._page_socket_previous[client_id] = socket_state
                stale = (
                    socket_state == "OPEN"
                    and isinstance(age_ms, (int, float))
                    and not isinstance(age_ms, bool)
                    and float(age_ms) >= 15_000.0
                )
                if stale and not self._page_stale_warned.get(client_id):
                    self._page_stale_warned[client_id] = True
                    LOGGER.warning(
                        "page socket client=%s OPEN but no inbound message for %.1fs "
                        "(visibility=%s)",
                        client_id,
                        float(age_ms) / 1000.0,
                        envelope.get("visibility", "unknown"),
                    )
                elif not stale:
                    self._page_stale_warned.pop(client_id, None)
                self.client_status[client_id] = {
                    "socket": socket_state,
                    "last_message_age_ms": age_ms,
                    "visibility": str(envelope.get("visibility", "unknown")),
                    "received_at": time.time(),
                }
            return
        if source == CONTROL_SOURCE:
            action = str(envelope.get("action") or "").strip().lower()
            if action:
                self.control_requested = action
                LOGGER.info("extension control request: %s", action)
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
        if client_id is not None and str(envelope.get("direction")) == "in":
            active_id = protocol.parse_tick_active_id(data)
            if active_id is not None:
                aid = int(active_id)
                now = time.time()
                self.owner_of[aid] = client_id
                clients = self.active_clients.setdefault(aid, {})
                clients[client_id] = now
                connected = set(self.client_ids.values())
                streaming = sorted(cid for cid in clients if cid in connected)
                if len(streaming) > 1:
                    signature = tuple(streaming)
                    if self._multi_client_warned.get(aid) != signature:
                        self._multi_client_warned[aid] = signature
                        LOGGER.warning(
                            "active_id=%d is streamed by %d extension clients %s; "
                            "duplicate frames are deduplicated at tick ingress",
                            aid,
                            len(streaming),
                            streaming,
                        )
                else:
                    self._multi_client_warned.pop(aid, None)

    def client_for(self, active_id: int) -> Optional[int]:
        """The client whose chart streams ``active_id``, if it is still open."""

        aid = int(active_id)
        connected = set(self.client_ids.values())
        clients = self.active_clients.get(aid) or {}
        available = {
            cid: seen for cid, seen in clients.items() if cid in connected
        }
        if available:
            owner = max(available, key=lambda cid: available[cid])
            self.owner_of[aid] = owner
            return owner
        owner = self.owner_of.get(aid)
        if owner is None:
            return None
        if owner not in connected:
            self.owner_of.pop(aid, None)
            return None
        return owner

    def _socket_for(self, client_id: int) -> Optional[Any]:
        for websocket, known in self.client_ids.items():
            if known == client_id:
                return websocket
        return None

    def _some_client(self) -> Optional[Any]:
        """One connected client, preferring the lowest id for determinism."""

        known = [
            (self.client_ids[websocket], websocket)
            for websocket in self.clients
            if websocket in self.client_ids
        ]
        if not known:
            return None
        return min(known, key=lambda item: item[0])[1]

    def find_ack(
        self,
        action: str,
        *,
        request_id: Optional[Any] = None,
        since: Optional[float] = None,
    ) -> Optional[dict]:
        for ack in reversed(self.ack_history):
            if ack.get("action") != action:
                continue
            if request_id is not None and ack.get("id") != request_id:
                continue
            if since is not None and float(ack.get("at", 0.0)) < float(since):
                continue
            return dict(ack)
        return None

    async def publish_status(self, payload: Mapping[str, Any]) -> int:
        """Push an operator status document to the extension clients."""

        return await self.send_all(
            {"source": SYSTEM_STATUS_SOURCE, "status": dict(payload)}
        )

    async def send_all(self, message: Mapping[str, Any]) -> int:
        """Broadcast to every connected client.

        Only the history tool uses this, because it must page whichever chart is
        open. Orders and account requests never broadcast.
        """

        payload = json.dumps(message, ensure_ascii=False)
        sent = 0
        for websocket in list(self.clients):
            try:
                await websocket.send(payload)
                sent += 1
            except Exception:
                self.clients.discard(websocket)
        return sent

    async def send_one(
        self,
        message: Mapping[str, Any],
        *,
        active_id: Optional[int] = None,
        client_id: Optional[int] = None,
    ) -> int:
        """Send to exactly one client: the asset's owner, a named client, or any."""

        if active_id is not None:
            owner = self.client_for(active_id)
            if owner is not None:
                client_id = owner
        websocket = (
            self._socket_for(client_id) if client_id is not None else None
        )
        if websocket is None:
            websocket = self._some_client()
        if websocket is None:
            return 0
        try:
            await websocket.send(json.dumps(message, ensure_ascii=False))
        except Exception:
            self.clients.discard(websocket)
            self.client_ids.pop(websocket, None)
            return 0
        return 1

    async def send_frame(
        self,
        frame: Mapping[str, Any],
        *,
        active_id: Optional[int] = None,
        client_id: Optional[int] = None,
    ) -> int:
        return await self.send_one(
            {
                "source": COMMAND_SOURCE,
                "action": "send",
                "frame": frame,
                "id": 1,
            },
            active_id=active_id,
            client_id=client_id,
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
