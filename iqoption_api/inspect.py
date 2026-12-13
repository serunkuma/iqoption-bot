"""Read a frame log and explain what happened, without guessing.

Two kinds of log exist and both are accepted:

* ``data/capture/<session>/frames.jsonl`` — written by the history tool, one
  ``{"kind": "frame", "payload": "<json>"}`` record per line.
* ``data/trade/frames-<stamp>.jsonl`` — written by ``trade buy --log-frames``,
  one ``{"t": ..., "direction": ..., "payload": "<json>"}`` record per line.

The report pairs each order request with the reply that shares its
``request_id`` and the settlement that names its ``option_id``. That pairing is
the evidence every protocol claim in this package rests on.

Nothing here is specific to one session: point it at any log.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence

from . import protocol

#: The proven order request.
ORDER_NAME = "binary-options.open-option"

#: Substrings that suggest an order request we have not identified yet.
ORDER_HINTS = ("open-option", "buy", "deal")

#: JSON keys that carry a quote or payout figure; used to hunt the payout
#: source. The colon is part of the needle so a ``"quotes"`` microservice name
#: cannot produce a false match. ``commissions`` is included because the payout
#: is derived from it (``100 - commission``).
PAYOUT_HINTS = (
    '"profit_percent":',
    '"profit_income":',
    '"payout":',
    '"commissions":',
    '"commission":',
)

MAX_PAYLOAD_CHARS = 4000

DEFAULT_LIMIT = 40


@dataclass(frozen=True)
class Frame:
    """One WebSocket frame, normalised."""

    direction: str
    name: str
    request_id: Optional[str]
    payload: Mapping[str, Any]
    at: Optional[float] = None
    source: str = ""

    def render(self, *, limit: int = MAX_PAYLOAD_CHARS) -> str:
        body = json.dumps(self.payload, indent=2, ensure_ascii=False, default=str)
        if len(body) > limit:
            body = body[:limit] + "\n… truncated"
        header = f"[{self.direction}] {self.name}"
        if self.request_id:
            header += f"  request_id={self.request_id}"
        if self.at is not None:
            header += f"  t={self.at:.3f}"
        return f"{header}\n{body}"

    def brief(self) -> str:
        rid = f" rid={self.request_id}" if self.request_id else ""
        when = f" t={self.at:.3f}" if self.at is not None else ""
        return f"{self.direction:>3}  {self.name}{rid}{when}"


@dataclass(frozen=True)
class OrderRecord:
    """One order request with everything the broker said about it."""

    request: Frame
    replies: tuple[Frame, ...] = ()
    settlement: Optional[Frame] = None
    option_id: Optional[int] = None
    result: str = ""

    @property
    def confirmed(self) -> bool:
        return self.option_id is not None

    @property
    def outcome(self) -> str:
        if self.result:
            return self.result
        return "unsettled" if self.confirmed else "unconfirmed"

    def describe(self) -> str:
        direction = ""
        stake = ""
        size = ""
        body = _body(self.request.payload)
        if body:
            direction = str(body.get("direction", ""))
            stake = _number(body.get("price"))
            size = _number(body.get("expiration_size"))
        parts = [f"{direction or '?'}"]
        if stake:
            parts.append(f"stake={stake}")
        if size:
            parts.append(f"size={size}s")
        if self.option_id is not None:
            parts.append(f"option={self.option_id}")
        parts.append(self.outcome)
        return "  ".join(parts)


@dataclass(frozen=True)
class Report:
    """Everything the inspector found in one log."""

    path: Path
    frames: tuple[Frame, ...]
    orders: tuple[OrderRecord, ...]
    names: Mapping[tuple[str, str], int] = field(default_factory=dict)

    @property
    def settled(self) -> list[OrderRecord]:
        return [order for order in self.orders if order.result]

    def lines(self) -> list[str]:
        out = [f"log     : {self.path}", f"frames  : {len(self.frames)}"]
        out.append(f"orders  : {len(self.orders)}")

        if not self.orders:
            out.append("")
            out.append("No order request in this log.")
            out.append("  Place one demo trade while a log is being written.")
            return out

        for index, order in enumerate(self.orders, start=1):
            out.append("")
            out.append(f"=== order {index}: {order.describe()} ===")
            out.append(order.request.render())
            for reply in order.replies:
                out.append("")
                out.append("--- reply ---")
                out.append(reply.render())
            if order.settlement is not None:
                out.append("")
                out.append("--- settlement ---")
                out.append(order.settlement.render())

        return out


def _number(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    return f"{value:g}"


def _body(data: Mapping[str, Any]) -> Mapping[str, Any]:
    message = data.get("msg")
    if isinstance(message, Mapping):
        body = message.get("body")
        if isinstance(body, Mapping):
            return body
    return {}


def _inner_name(data: Mapping[str, Any]) -> str:
    message = data.get("msg")
    if isinstance(message, Mapping):
        name = message.get("name")
        if isinstance(name, str):
            return name
    name = data.get("name")
    return name if isinstance(name, str) else ""


def _payload(record: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    raw = record.get("payload")
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None
    if isinstance(raw, Mapping):
        return dict(raw)
    # A bare payload, as written by some ad-hoc probes.
    if "name" in record:
        return dict(record)
    return None


def _timestamp(record: Mapping[str, Any]) -> Optional[float]:
    """Seconds since the epoch, accepting either millisecond or second logs."""

    raw = record.get("t_recv", record.get("t"))
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    # The history tool stamps milliseconds; the trade tool stamps seconds.
    return value / 1000.0 if value > 1e11 else value


def _frame(record: Mapping[str, Any], data: Mapping[str, Any]) -> Frame:
    request_id = data.get("request_id")
    return Frame(
        direction=str(record.get("direction", "?")),
        name=_inner_name(data),
        request_id=str(request_id) if request_id is not None else None,
        payload=data,
        at=_timestamp(record),
    )


def read_frames(path: Path | str) -> list[Frame]:
    """Parse a frame log, skipping anything unreadable."""

    frames: list[Frame] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            if record.get("kind") not in (None, "frame"):
                continue
            data = _payload(record)
            if data is None:
                continue
            frames.append(_frame(record, data))
    return frames


def order_requests(frames: Iterable[Frame]) -> list[Frame]:
    """Outgoing frames that place an order."""

    found: list[Frame] = []
    for frame in frames:
        if frame.direction != "out":
            continue
        lowered = frame.name.lower()
        if lowered == ORDER_NAME or any(hint in lowered for hint in ORDER_HINTS):
            found.append(frame)
    return found


def replies(frames: Iterable[Frame], request_id: Optional[str]) -> list[Frame]:
    """Incoming frames that answer ``request_id``."""

    if not request_id:
        return []
    return [
        frame
        for frame in frames
        if frame.direction == "in" and frame.request_id == str(request_id)
    ]


def settlements(frames: Iterable[Frame]) -> list[Frame]:
    """Position events that opened, won, or lost an option."""

    found: list[Frame] = []
    for frame in frames:
        if frame.direction != "in":
            continue
        event = protocol.parse_position_changed(frame.payload)
        if event is not None:
            found.append(frame)
    return found


def payout_candidates(frames: Iterable[Frame]) -> list[Frame]:
    """Frames mentioning a payout or quote key, in arrival order."""

    found: list[Frame] = []
    for frame in frames:
        text = json.dumps(frame.payload, ensure_ascii=False, default=str)
        if any(hint in text for hint in PAYOUT_HINTS):
            found.append(frame)
    return found


def grep(frames: Iterable[Frame], needle: str, *, limit: int = DEFAULT_LIMIT) -> list[Frame]:
    """Frames whose payload contains ``needle`` (case-insensitive)."""

    lowered = needle.lower()
    found: list[Frame] = []
    for frame in frames:
        text = json.dumps(frame.payload, ensure_ascii=False, default=str).lower()
        if lowered in text:
            found.append(frame)
            if len(found) >= limit:
                break
    return found


def _option_id(frame: Frame) -> Optional[int]:
    event = protocol.parse_position_changed(frame.payload)
    if event is None:
        return None
    try:
        return int(event["option_id"])
    except (KeyError, TypeError, ValueError):
        return None


def _result(frame: Frame) -> str:
    event = protocol.parse_position_changed(frame.payload)
    if event is None:
        return ""
    return str(event.get("result", ""))


def _confirmed_option_id(order: Frame, answered: Sequence[Frame]) -> Optional[int]:
    for reply in answered:
        parsed = protocol.parse_option(reply.payload)
        if parsed is not None:
            return parsed.option_id
    return None


def build_report(path: Path | str) -> Report:
    """Pair orders with their replies and settlements."""

    frames = read_frames(path)
    events = settlements(frames)
    records: list[OrderRecord] = []

    for request in order_requests(frames):
        answered = replies(frames, request.request_id)
        option_id = _confirmed_option_id(request, answered)
        matched: Optional[Frame] = None
        if option_id is not None:
            for event in events:
                if _option_id(event) != option_id:
                    continue
                if _result(event) in (protocol.RESULT_WIN, protocol.RESULT_LOSE):
                    matched = event
                    break
        records.append(
            OrderRecord(
                request=request,
                replies=tuple(answered),
                settlement=matched,
                option_id=option_id,
                result=_result(matched) if matched is not None else "",
            )
        )

    names = Counter((frame.direction, frame.name) for frame in frames)
    return Report(
        path=Path(path),
        frames=tuple(frames),
        orders=tuple(records),
        names=dict(names),
    )


def name_lines(report: Report, *, limit: int = 30) -> list[str]:
    """Frame counts by direction and name, most frequent first."""

    out = [f"log     : {report.path}", f"frames  : {len(report.frames)}", ""]
    for (direction, name), count in sorted(
        report.names.items(), key=lambda item: item[1], reverse=True
    )[:limit]:
        out.append(f"{count:6d}  [{direction}] {name}")
    return out


def iter_logs(root: Path | str) -> Iterator[Path]:
    """Every frame log under ``root``, oldest first."""

    base = Path(root)
    for path in sorted(base.glob("capture/*/frames.jsonl")):
        yield path
    for path in sorted(base.glob("trade/frames-*.jsonl")):
        yield path


def latest_log(root: Path | str) -> Optional[Path]:
    """The most recently modified frame log under ``root``."""

    logs = list(iter_logs(root))
    if not logs:
        return None
    return max(logs, key=lambda path: path.stat().st_mtime)


def contains_order(path: Path | str) -> bool:
    """Cheap check: does this log contain an order request yet?"""

    try:
        handle = Path(path).open("r", encoding="utf-8")
    except OSError:
        return False
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict) or record.get("direction") != "out":
                continue
            data = _payload(record)
            if data is None:
                continue
            lowered = _inner_name(data).lower()
            if lowered == ORDER_NAME or any(hint in lowered for hint in ORDER_HINTS):
                return True
    return False


def render(path: Path | str) -> list[str]:
    """Backwards-compatible single-call report."""

    return build_report(path).lines()
