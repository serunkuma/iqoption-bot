"""Tests for the capture server: frame writing, acks, and outbound commands."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from tools.history_data.capture import (
    ACK_SOURCE,
    CAPTURE_SOURCE,
    CaptureServer,
    CaptureWriter,
)


def frame_envelope(payload: dict, direction: str = "in") -> dict:
    return {
        "source": CAPTURE_SOURCE,
        "direction": direction,
        "t": 1,
        "payload": json.dumps(payload),
    }


class FakeSocket:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[str] = []
        self.fail = fail

    async def send(self, payload: str) -> None:
        if self.fail:
            raise RuntimeError("closed")
        self.sent.append(payload)


class CaptureWriterTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.writer = CaptureWriter(root=self.root, session_id="s1")
        self.server = CaptureServer("127.0.0.1", 8766, self.writer)

    def tearDown(self) -> None:
        self.writer.close()
        self._tmp.cleanup()

    def test_counts_frames_and_candles(self) -> None:
        self.server._handle(json.dumps(frame_envelope({"name": "candles"})))
        self.server._handle(json.dumps(frame_envelope({"name": "timeSync"})))
        self.assertEqual(2, self.writer.frames)
        self.assertEqual(1, self.writer.candles)

    def test_frames_are_remembered_for_lookup(self) -> None:
        self.server._handle(
            json.dumps(
                frame_envelope(
                    {"name": "candle-generated", "msg": {"active_id": 2148, "close": 185.5}}
                )
            )
        )
        self.assertEqual(185.5, self.server.last_price(2148))

    def test_ack_is_counted_not_stored_as_a_frame(self) -> None:
        self.server._handle(
            json.dumps({"source": ACK_SOURCE, "action": "send", "ok": True})
        )
        self.assertEqual(1, self.server.acks)
        self.assertEqual(0, self.writer.frames)

    def test_malformed_message_is_ignored(self) -> None:
        self.server._handle("not json")
        self.server._handle(json.dumps(["not", "a", "dict"]))
        self.assertEqual(0, self.writer.frames)


class SendAllTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.writer = CaptureWriter(root=self.root, session_id="s1")
        self.server = CaptureServer("127.0.0.1", 8766, self.writer)

    def tearDown(self) -> None:
        self.writer.close()
        self._tmp.cleanup()

    def test_sends_to_every_client(self) -> None:
        first, second = FakeSocket(), FakeSocket()
        self.server.clients.update({first, second})
        sent = asyncio.run(
            self.server.send_all({"action": "pan", "pixels": 400, "id": 1})
        )
        self.assertEqual(2, sent)
        for socket in (first, second):
            self.assertEqual(1, len(socket.sent))
            self.assertEqual(400, json.loads(socket.sent[0])["pixels"])

    def test_no_clients_returns_zero(self) -> None:
        self.assertEqual(0, asyncio.run(self.server.send_all({"action": "pan"})))

    def test_failed_client_is_dropped(self) -> None:
        good, bad = FakeSocket(), FakeSocket(fail=True)
        self.server.clients.update({good, bad})
        sent = asyncio.run(self.server.send_all({"action": "pan"}))
        self.assertEqual(1, sent)
        self.assertIn(good, self.server.clients)
        self.assertNotIn(bad, self.server.clients)


if __name__ == "__main__":
    unittest.main()
