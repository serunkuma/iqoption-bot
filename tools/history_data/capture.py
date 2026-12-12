"""Frame capture server for reverse engineering.

The Chrome extension forwards every WebSocket frame — in both directions — to
this server, which appends them to a JSONL session file. Markers delimit one UI
action, so the review step can isolate the frames that an action actually caused.

Capture is evidence gathering only. Nothing here sends a frame to the broker.
"""

from __future__ import annotations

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
MARKER_SOURCE = "IQ_MARK"


def new_session_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return stamp


@dataclass
class CaptureWriter:
    """Append-only JSONL writer for one capture session."""

    root: Path
    session_id: str
    frames: int = 0
    markers: int = 0
    _path: Path = field(init=False, repr=False)
    _handle: Any = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        directory = self.root / self.session_id
        directory.mkdir(parents=True, exist_ok=True)
        self._path = directory / "frames.jsonl"
        self._handle = self._path.open("a", encoding="utf-8", newline="\n")
        self._write(
            {
                "kind": "session_start",
                "t": _now_ms(),
                "session": self.session_id,
            }
        )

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
        line = {
            "kind": "frame",
            "t_recv": _now_ms(),
            "t_browser": envelope.get("t"),
            "direction": envelope.get("direction", "?"),
            "bytes": len(payload),
            "name": _frame_name(payload),
            "payload": payload,
        }
        self._write(line)
        self.frames += 1

    def write_marker(self, label: str) -> None:
        self._write({"kind": "marker", "t": _now_ms(), "label": label})
        self.markers += 1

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


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _frame_name(payload: str) -> Optional[str]:
    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("name")
    if isinstance(name, str):
        return name
    return None


async def serve_capture(
    host: str,
    port: int,
    writer: CaptureWriter,
    *,
    stop: Optional[Any] = None,
) -> None:
    """Accept extension frames and the ``mark`` command until stopped."""

    async def handler(websocket: Any) -> None:
        async for raw in websocket:
            try:
                envelope = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(envelope, dict):
                continue
            source = envelope.get("source")
            if source == MARKER_SOURCE:
                label = str(envelope.get("label", "")).strip() or "mark"
                writer.write_marker(label)
                LOGGER.info("[MARK] %s (frames=%d)", label, writer.frames)
            elif source == CAPTURE_SOURCE:
                writer.write_frame(envelope)

    async with websockets.serve(
        handler,
        host,
        port,
        ping_interval=20,
        ping_timeout=20,
        max_size=8 * 1024 * 1024,
    ):
        LOGGER.info(
            "Listening for extension frames on ws://%s:%d (session=%s)",
            host,
            port,
            writer.session_id,
        )
        if stop is None:
            await _forever()
        else:
            await stop.wait()


async def _forever() -> None:
    import asyncio

    await asyncio.Future()
