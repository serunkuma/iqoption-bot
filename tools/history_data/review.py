"""Review a capture session and surface candidate history frames.

A review answers one question: *did we catch the frame that asks the broker for
history, and do we have its response?* It makes no protocol assumptions — it
groups frames by marker window, counts frame names, and flags outgoing frames
whose body looks like a range request.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

#: Body keys that suggest a paginated history request.
RANGE_KEYS = ("active_id", "size", "count", "to", "from", "offset", "limit")

#: Name fragments that suggest history or candle traffic.
HISTORY_HINTS = ("candle", "history", "chart", "tick", "price")


@dataclass(frozen=True)
class CapturedFrame:
    direction: str
    name: Optional[str]
    payload: str
    t_recv: int

    def parsed(self) -> Optional[dict[str, Any]]:
        try:
            data = json.loads(self.payload)
        except (json.JSONDecodeError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    def request_name(self) -> Optional[str]:
        """Unwrap the broker's ``sendMessage`` envelope when present."""

        data = self.parsed()
        if data is None:
            return None
        inner = data.get("msg")
        if isinstance(inner, Mapping):
            name = inner.get("name")
            if isinstance(name, str):
                return name
        name = data.get("name")
        return name if isinstance(name, str) else None

    def request_body(self) -> dict[str, Any]:
        data = self.parsed() or {}
        inner = data.get("msg")
        if isinstance(inner, Mapping):
            body = inner.get("body")
            if isinstance(body, Mapping):
                return dict(body)
            params = inner.get("params")
            if isinstance(params, Mapping):
                return dict(params)
        body = data.get("body")
        return dict(body) if isinstance(body, Mapping) else {}


@dataclass
class Window:
    label: str
    frames: list[CapturedFrame] = field(default_factory=list)

    def outgoing_names(self) -> Counter[str]:
        return Counter(
            frame.request_name()
            for frame in self.frames
            if frame.direction == "out" and frame.request_name()
        )

    def incoming_names(self) -> Counter[str]:
        return Counter(
            frame.name for frame in self.frames if frame.direction == "in" and frame.name
        )


@dataclass(frozen=True)
class Candidate:
    window: str
    name: str
    body: Mapping[str, Any]
    score: int
    response_names: tuple[str, ...]


@dataclass
class ReviewReport:
    session: str
    path: Path
    total_frames: int
    windows: list[Window]
    candidates: list[Candidate]
    unmarked: list[CapturedFrame]

    def describe(self) -> list[str]:
        lines = [
            f"session     : {self.session}",
            f"frames      : {self.total_frames}",
            f"windows     : {len(self.windows)}",
            f"candidates  : {len(self.candidates)}",
        ]
        for window in self.windows:
            lines.append("")
            lines.append(f"[window] {window.label}  frames={len(window.frames)}")
            for name, count in window.outgoing_names().most_common(8):
                lines.append(f"  out  {name:<32} {count}")
            for name, count in window.incoming_names().most_common(8):
                lines.append(f"  in   {name:<32} {count}")
        if self.candidates:
            lines.append("")
            lines.append("history candidates:")
            for index, candidate in enumerate(self.candidates, start=1):
                lines.append(
                    f"  {index}. {candidate.name}  score={candidate.score}  "
                    f"window={candidate.window}"
                )
                lines.append(f"     body={json.dumps(dict(candidate.body), sort_keys=True)}")
                if candidate.response_names:
                    lines.append(
                        f"     responses={', '.join(candidate.response_names)}"
                    )
        else:
            lines.append("")
            lines.append("no history candidate found")
            lines.append("  -> scroll the chart back while listening, then re-run review")
        return lines


def load_session(path: Path) -> tuple[str, list[Any]]:
    """Read a ``frames.jsonl`` file into raw records."""

    records: list[Any] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                records.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
    return Path(path).parent.name, records


def analyze(session_path: Path) -> ReviewReport:
    """Group a session by markers and score outgoing range requests."""

    session_path = Path(session_path)
    session_id, records = load_session(session_path)

    windows: list[Window] = []
    unmarked: list[CapturedFrame] = []
    current = Window(label="(before first marker)")
    total = 0

    for record in records:
        if not isinstance(record, dict):
            continue
        kind = record.get("kind")
        if kind == "marker":
            if current.frames:
                windows.append(current)
            current = Window(label=str(record.get("label", "mark")))
            continue
        if kind != "frame":
            continue
        total += 1
        frame = CapturedFrame(
            direction=str(record.get("direction", "?")),
            name=record.get("name"),
            payload=str(record.get("payload", "")),
            t_recv=int(record.get("t_recv", 0)),
        )
        if current.label.startswith("(before"):
            unmarked.append(frame)
        else:
            current.frames.append(frame)

    if current.frames:
        windows.append(current)

    candidates: list[Candidate] = []
    for window in windows:
        incoming = [name for name, _ in window.incoming_names().most_common(6)]
        for frame in window.frames:
            if frame.direction != "out":
                continue
            name = frame.request_name()
            if not name:
                continue
            body = frame.request_body()
            score = _score(name, body)
            if score <= 0:
                continue
            candidates.append(
                Candidate(
                    window=window.label,
                    name=name,
                    body=body,
                    score=score,
                    response_names=tuple(incoming),
                )
            )

    candidates.sort(key=lambda item: item.score, reverse=True)
    return ReviewReport(
        session=session_id,
        path=session_path,
        total_frames=total,
        windows=windows,
        candidates=candidates,
        unmarked=unmarked,
    )


def _score(name: str, body: Mapping[str, Any]) -> int:
    score = 0
    lowered = name.lower()
    for hint in HISTORY_HINTS:
        if hint in lowered:
            score += 2
    for key in RANGE_KEYS:
        if key in body:
            score += 1
    if "active_id" in body and any(key in body for key in ("to", "count", "size")):
        score += 2
    return score


def render_markdown(report: ReviewReport, *, max_examples: int = 3) -> str:
    """Render the report for a human and for the protocol document."""

    lines = [
        f"# Capture Review — {report.session}",
        "",
        f"- frames: {report.total_frames}",
        f"- windows: {len(report.windows)}",
        f"- candidates: {len(report.candidates)}",
        "",
    ]

    for window in report.windows:
        lines.append(f"## Window: {window.label}")
        lines.append("")
        lines.append(f"frames: {len(window.frames)}")
        lines.append("")
        lines.append("| direction | name | count |")
        lines.append("|---|---|---|")
        for name, count in window.outgoing_names().most_common():
            lines.append(f"| out | `{name}` | {count} |")
        for name, count in window.incoming_names().most_common():
            lines.append(f"| in | `{name}` | {count} |")
        lines.append("")

    if report.candidates:
        lines.append("## History Candidates")
        lines.append("")
        for candidate in report.candidates[:max_examples]:
            lines.append(f"### `{candidate.name}` (score {candidate.score})")
            lines.append("")
            lines.append(f"window: `{candidate.window}`")
            lines.append("")
            lines.append("```json")
            lines.append(json.dumps(dict(candidate.body), indent=2, sort_keys=True))
            lines.append("```")
            lines.append("")
            if candidate.response_names:
                names = ", ".join(f"`{name}`" for name in candidate.response_names)
                lines.append(f"incoming in window: {names}")
                lines.append("")
    else:
        lines.append("## No History Candidate")
        lines.append("")
        lines.append(
            "No outgoing range request was found. Scroll the chart backwards while "
            "the listener is running and review again."
        )
        lines.append("")

    return "\n".join(lines)


def latest_session(capture_root: Path) -> Path:
    """Return the newest session's ``frames.jsonl``."""

    root = Path(capture_root)
    if not root.is_dir():
        raise FileNotFoundError(f"no capture root at {root}")
    sessions = sorted((path for path in root.iterdir() if path.is_dir()), reverse=True)
    for session in sessions:
        frames = session / "frames.jsonl"
        if frames.is_file():
            return frames
    raise FileNotFoundError(f"no capture session under {root}")


def iter_records(path: Path) -> Iterable[dict[str, Any]]:
    _, records = load_session(path)
    for record in records:
        if isinstance(record, dict):
            yield record
