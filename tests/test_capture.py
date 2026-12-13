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
    COMMAND_SOURCE,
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

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_counts_frames_and_candles(self) -> None:
        writer = CaptureWriter(root=self.root, session_id="s1")
        server = CaptureServer("127.0.0.1", 8766, writer)
        server._handle_message(json.dumps(frame_envelope({"name": "candles"})))
        server._handle_message(json.dumps(frame_envelope({"name": "timeSync"})))
        writer.close()
        self.assertEqual(2, writer.frames)
        self.assertEqual(1, writer.candles)

    def test_ack_is_counted_not_stored_as_a_frame(self) -> None:
        writer = CaptureWriter(root=self.root, session_id="s1")
        server = CaptureServer("127.0.0.1", 8766, writer)
        server._handle_message(json.dumps({"source": ACK_SOURCE, "action": "pan", "ok": True}))
        writer.close()
        self.assertEqual(1, server.acks)
        self.assertEqual(0, writer.frames)

    def test_malformed_message_is_ignored(self) -> None:
        writer = CaptureWriter(root=self.root, session_id="s1")
        server = CaptureServer("127.0.0.1", 8766, writer)
        server._handle_message("not json")
        server._handle_message(json.dumps(["not", "a", "dict"]))
        writer.close()
        self.assertEqual(0, writer.frames)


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
            self.server.send_all(
                {"source": COMMAND_SOURCE, "action": "pan", "pixels": 400, "id": 1}
            )
        )
        self.assertEqual(2, sent)
        for socket in (first, second):
            self.assertEqual(1, len(socket.sent))
            payload = json.loads(socket.sent[0])
            self.assertEqual("pan", payload["action"])
            self.assertEqual(400, payload["pixels"])

    def test_no_clients_returns_zero(self) -> None:
        self.assertEqual(0, asyncio.run(self.server.send_all({"action": "pan"})))

    def test_failed_client_is_dropped(self) -> None:
        good, bad = FakeSocket(), FakeSocket(fail=True)
        self.server.clients.update({good, bad})
        sent = asyncio.run(self.server.send_all({"action": "pan"}))
        self.assertEqual(1, sent)
        self.assertIn(good, self.server.clients)
        self.assertNotIn(bad, self.server.clients)

    def test_command_is_journalled(self) -> None:
        self.server.clients.add(FakeSocket())
        asyncio.run(self.server.send_all({"source": COMMAND_SOURCE, "action": "pan"}))
        self.writer.close()
        records = [
            json.loads(line)
            for line in self.writer.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        commands = [record for record in records if record.get("kind") == "command"]
        self.assertEqual(1, len(commands))
        self.assertEqual("pan", commands[0]["action"])
        self.assertEqual(1, commands[0]["clients"])


if __name__ == "__main__":
    unittest.main()
