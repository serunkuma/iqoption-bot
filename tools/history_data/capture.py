"""Receive WebSocket frames from the Chrome extension, and send commands back.

The extension forwards every frame in both directions to a local socket. This
module appends them to a JSONL session file and exposes ``send_all`` so the tool
can ask the page to do something (pan the chart, reload, …).
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import websockets

LOGGER = logging.getLogger("iqoption_bot.history_data.capture")

DEFAULT_CAPTURE_HOST = "127.0.0.1"
DEFAULT_CAPTURE_PORT = 8766

CAPTURE_SOURCE = "IQ_CAPTURE"
COMMAND_SOURCE = "IQ_COMMAND"
ACK_SOURCE = "IQ_ACK"

#: Frame names that carry history bars.
CANDLE_FRAME = "candles"


def new_session_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


@dataclass
class CaptureWriter:
    """Append-only JSONL writer for one capture session."""

    root: Path
    session_id: str
    frames: int = 0
    candles: int = 0
    _path: Path = field(init=False, repr=False)
    _handle: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        directory = self.root / self.session_id
        directory.mkdir(parents=True, exist_ok=True)
        self._path = directory / "frames.jsonl"
        self._handle = self._path.open("a", encoding="utf-8", newline="\n")
        self._write({"kind": "session_start", "t": _now_ms(), "session": self.session_id})

    @property
    def path(self) -> Path:
        return self._path

    @property
    def directory(self) -> Path:
        return self._path.parent

    def write_frame(self, envelope: Mapping[str, Any]) -> None:
        payload = envelope.get("payload")
        if not isinstance(payload, str):
            return
        name = _frame_name(payload)
        self._write(
            {
                "kind": "frame",
                "t_recv": _now_ms(),
                "t_browser": envelope.get("t"),
                "direction": envelope.get("direction", "?"),
                "bytes": len(payload),
                "name": name,
                "payload": payload,
            }
        )
        self.frames += 1
        if name == CANDLE_FRAME:
            self.candles += 1

    def write_command(self, command: Mapping[str, Any], clients: int) -> None:
        self._write(
            {
                "kind": "command",
                "t": _now_ms(),
                "clients": clients,
                **{key: value for key, value in command.items() if key != "source"},
            }
        )

    def close(self) -> None:
        if self._handle is not None:
            try:
                self._write({"kind": "session_end", "t": _now_ms()})
                self._handle.flush()
            finally:
                self._handle.close()
                self._handle = None

    def _write(self, line: Mapping[str, Any]) -> None:
        self._handle.write(json.dumps(line, ensure_ascii=False) + "\n")
        self._handle.flush()


def _frame_name(payload: str) -> Optional[str]:
    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("name")
    return name if isinstance(name, str) else None


@dataclass
class CaptureServer:
    """Serves the extension socket and can push commands back to the page."""

    host: str
    port: int
    writer: CaptureWriter
    clients: set = field(default_factory=set, repr=False)
    acks: int = 0

    async def serve(self, *, stop: Optional[asyncio.Event] = None) -> None:
        async def handler(websocket: Any) -> None:
            self.clients.add(websocket)
            LOGGER.info("extension connected (%d client(s))", len(self.clients))
            try:
                async for raw in websocket:
                    self._handle_message(raw)
            except websockets.ConnectionClosed:
                pass
            finally:
                self.clients.discard(websocket)
                LOGGER.info("extension disconnected (%d client(s))", len(self.clients))

        async with websockets.serve(
            handler,
            self.host,
            self.port,
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
        ):
            LOGGER.info(
                "Listening on ws://%s:%d (session=%s)",
                self.host,
                self.port,
                self.writer.session_id,
            )
            if stop is None:
                await asyncio.Future()
            else:
                await stop.wait()

    def _handle_message(self, raw: Any) -> None:
        try:
            envelope = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(envelope, dict):
            return
        source = envelope.get("source")
        if source == CAPTURE_SOURCE:
            self.writer.write_frame(envelope)
        elif source == ACK_SOURCE:
            self.acks += 1
            LOGGER.info(
                "ack: action=%s ok=%s", envelope.get("action"), envelope.get("ok")
            )

    async def send_all(self, message: Mapping[str, Any]) -> int:
        """Send one command to every connected extension. Returns the count sent."""

        payload = json.dumps(message, ensure_ascii=False)
        sent = 0
        for websocket in list(self.clients):
            try:
                await websocket.send(payload)
                sent += 1
            except Exception:
                self.clients.discard(websocket)
        self.writer.write_command(message, sent)
        return sent
