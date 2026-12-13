"""Frame capture for the history tool.

The socket itself lives in :mod:`iqoption_api.transport`; this module only adds
the JSONL session writer, so capture and trading share one bridge.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from iqoption_api.transport import (
    ACK_SOURCE,
    CAPTURE_SOURCE,
    COMMAND_SOURCE,
    DEFAULT_HOST as DEFAULT_CAPTURE_HOST,
    DEFAULT_PORT as DEFAULT_CAPTURE_PORT,
    ExtensionBridge,
)

__all__ = [
    "ACK_SOURCE",
    "CAPTURE_SOURCE",
    "COMMAND_SOURCE",
    "CaptureServer",
    "CaptureWriter",
    "DEFAULT_CAPTURE_HOST",
    "DEFAULT_CAPTURE_PORT",
    "new_session_id",
]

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


class CaptureServer(ExtensionBridge):
    """The shared bridge, wired to a JSONL writer."""

    def __init__(self, host: str, port: int, writer: CaptureWriter) -> None:
        super().__init__(host=host, port=port, sink=writer.write_frame)
        self.writer = writer
