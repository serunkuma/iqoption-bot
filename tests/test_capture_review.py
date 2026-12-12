"""Tests for capture writing, review analysis, and the probe helpers."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.history_data.capture import CAPTURE_SOURCE, CaptureWriter
from tools.history_data.probe import auth_frame, summarize
from tools.history_data.review import analyze, latest_session, render_markdown


def frame(direction: str, payload: dict) -> dict:
    return {
        "source": CAPTURE_SOURCE,
        "direction": direction,
        "t": 1,
        "payload": json.dumps(payload),
    }


HISTORY_REQUEST = {
    "name": "sendMessage",
    "msg": {
        "name": "get-candles",
        "version": "2.0",
        "body": {"active_id": 76, "size": 60, "to": 1700000000, "count": 100},
    },
}
HISTORY_RESPONSE = {
    "name": "candles",
    "msg": {"active_id": 76, "candles": [[1700000000, 1, 2, 3, 4, 5]]},
}
UI_NOISE = {"name": "traders-payout", "msg": {"active_id": 76, "payout": 92}}


class CaptureWriterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_frames_and_markers_are_written(self) -> None:
        writer = CaptureWriter(root=self.root, session_id="20261212T100000000000Z")
        writer.write_frame(frame("out", HISTORY_REQUEST))
        writer.write_marker("page_load")
        writer.write_frame(frame("in", HISTORY_RESPONSE))
        writer.close()

        self.assertEqual(2, writer.frames)
        self.assertEqual(1, writer.markers)

        lines = [
            json.loads(raw)
            for raw in writer.path.read_text(encoding="utf-8").splitlines()
            if raw.strip()
        ]
        kinds = [line["kind"] for line in lines]
        self.assertEqual("session_start", kinds[0])
        self.assertIn("marker", kinds)
        self.assertEqual("session_end", kinds[-1])

    def test_non_string_payload_is_ignored(self) -> None:
        writer = CaptureWriter(root=self.root, session_id="s")
        writer.write_frame({"direction": "in", "payload": 123})
        writer.close()
        self.assertEqual(0, writer.frames)

    def test_parsed_name_is_recorded(self) -> None:
        writer = CaptureWriter(root=self.root, session_id="s")
        writer.write_frame(frame("out", HISTORY_REQUEST))
        writer.close()
        record = json.loads(
            writer.path.read_text(encoding="utf-8").splitlines()[1]
        )
        self.assertEqual("sendMessage", record["name"])
        self.assertEqual("out", record["direction"])


class ReviewTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.session_dir = self.root / "20261212T100000000000Z"
        self.session_dir.mkdir(parents=True)
        self.frames = self.session_dir / "frames.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_session(self, lines: list[dict]) -> None:
        self.frames.write_text(
            "\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8"
        )

    def record(self, direction: str, payload: dict) -> dict:
        return {
            "kind": "frame",
            "t_recv": 1,
            "direction": direction,
            "name": payload.get("name"),
            "payload": json.dumps(payload),
        }

    def marker(self, label: str) -> dict:
        return {"kind": "marker", "t": 1, "label": label}

    def test_history_request_is_found(self) -> None:
        self.write_session(
            [
                {"kind": "session_start"},
                self.marker("scroll_1"),
                self.record("out", HISTORY_REQUEST),
                self.record("in", HISTORY_RESPONSE),
                self.record("in", UI_NOISE),
                {"kind": "session_end"},
            ]
        )
        report = analyze(self.frames)
        self.assertEqual(3, report.total_frames)
        self.assertEqual(1, len(report.candidates))
        candidate = report.candidates[0]
        self.assertEqual("get-candles", candidate.name)
        self.assertEqual(76, candidate.body["active_id"])
        self.assertIn("candles", candidate.response_names)

    def test_no_history_request_reports_guidance(self) -> None:
        self.write_session(
            [
                self.marker("page_load"),
                self.record("in", UI_NOISE),
            ]
        )
        report = analyze(self.frames)
        self.assertEqual([], report.candidates)
        self.assertIn("Scroll the chart backwards", render_markdown(report))

    def test_markdown_lists_windows(self) -> None:
        self.write_session(
            [
                self.marker("scroll_1"),
                self.record("out", HISTORY_REQUEST),
            ]
        )
        markdown = render_markdown(analyze(self.frames))
        self.assertIn("## Window: scroll_1", markdown)
        self.assertIn("get-candles", markdown)

    def test_latest_session_picks_newest_directory(self) -> None:
        older = self.root / "20261211T100000000000Z"
        older.mkdir()
        (older / "frames.jsonl").write_text("", encoding="utf-8")
        self.frames.write_text("", encoding="utf-8")
        self.assertEqual(self.frames, latest_session(self.root))

    def test_latest_session_raises_when_empty(self) -> None:
        with self.assertRaises(FileNotFoundError):
            latest_session(self.root / "missing")


class ProbeHelperTest(unittest.TestCase):
    def test_auth_frame_shape(self) -> None:
        payload = json.loads(auth_frame("token"))
        self.assertEqual({"name": "ssid", "msg": "token"}, payload)

    def test_summary_detects_success(self) -> None:
        frames = [json.dumps({"name": "success", "msg": {"message": "ok"}})]
        text = "\n".join(summarize(frames))
        self.assertIn("authenticated", text)

    def test_summary_detects_error(self) -> None:
        frames = [json.dumps({"name": "fail", "msg": {"message": "bad"}})]
        text = "\n".join(summarize(frames))
        self.assertIn("rejected or error", text)

    def test_summary_is_inconclusive_without_signals(self) -> None:
        frames = [json.dumps({"name": "noise"})]
        text = "\n".join(summarize(frames))
        self.assertIn("inconclusive", text)


if __name__ == "__main__":
    unittest.main()
