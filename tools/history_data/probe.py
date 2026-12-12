"""Direct socket probe.

Connects to the broker with the local ``ssid``, prints what comes back, and
disconnects. Read-only: it never sends an order.

This exists to answer two questions before any client code is written:

1. Is the token still valid?
2. What do the handshake and initial payloads actually look like?
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from typing import Any, Optional

import websockets

LOGGER = logging.getLogger("iqoption_bot.history_data.probe")

DEFAULT_URL = "wss://iqoption.com/echo/websocket"
DEFAULT_SECONDS = 8.0
DEFAULT_MAX_FRAMES = 200

#: Names that mean the session token was accepted or rejected.
SUCCESS_NAMES = ("success", "profile", "balances", "instruments", "currency")


def auth_frame(ssid: str) -> str:
    """The first frame every authenticated connection sends."""

    return json.dumps({"name": "ssid", "msg": ssid})


def _name_of(raw: str) -> Optional[str]:
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("name")
    if isinstance(name, str):
        return name
    return None


async def probe(
    url: str,
    ssid: str,
    *,
    seconds: float = DEFAULT_SECONDS,
    max_frames: int = DEFAULT_MAX_FRAMES,
) -> list[str]:
    """Authenticate, collect frames for ``seconds``, then close."""

    frames: list[str] = []
    async with websockets.connect(url, ping_interval=20, ping_timeout=20) as socket:
        await socket.send(auth_frame(ssid))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while len(frames) < max_frames:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(socket.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            frames.append(raw)
    return frames


def summarize(frames: list[str], *, max_examples: int = 6) -> list[str]:
    """Turn raw frames into a readable verdict."""

    names = Counter(_name_of(frame) or "<unnamed>" for frame in frames)
    lines = [f"frames received : {len(frames)}", "names:"]
    for name, count in names.most_common():
        lines.append(f"  {name:<28} {count}")

    authenticated = any(name in SUCCESS_NAMES for name in names)
    rejected = any(name in ("fail", "error") for name in names)
    lines.append("")
    if authenticated and not rejected:
        lines.append("verdict : authenticated (session accepted)")
    elif rejected:
        lines.append("verdict : rejected or error frame received")
    else:
        lines.append("verdict : inconclusive (no success or error frame seen)")

    lines.append("")
    lines.append("examples:")
    seen: set[str] = set()
    for frame in frames:
        name = _name_of(frame) or "<unnamed>"
        if name in seen:
            continue
        seen.add(name)
        preview = frame if len(frame) <= 320 else frame[:317] + "..."
        lines.append(f"  [{name}] {preview}")
        if len(seen) >= max_examples:
            break
    return lines
