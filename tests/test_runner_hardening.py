"""Runner lifecycle hardening: port conflicts, cleanup, registry, stop markers."""

from __future__ import annotations

import io
import json
import socket
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from engines.runtime.runner_control import (
    clear_account_stop,
    list_active_runners,
    pending_stop_reason,
    register_active_runner,
    request_stop,
    stop_paths,
    unregister_active_runner,
    update_active_runner,
)
from iqoption_api.client import IQClient
from iqoption_api.errors import NotConnected, PortInUse
from iqoption_api.transport import ExtensionBridge, ensure_port_available
from tests.paper_helpers import write_settings
from tools.runner import cli as runner_tool_cli


class RunnerControlTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = write_settings(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_registry_register_update_unregister_and_stale(self) -> None:
        register_active_runner(
            self.settings,
            run_id="run-1",
            account="test",
            port=8768,
            pid=12345,
            mode="live",
            account_kind="live",
            signal_set="manual",
            signal_mode="manual",
            stake_mode="dynamic",
            started_at=1000.0,
        )
        rows = list_active_runners(self.settings)
        self.assertEqual(1, len(rows))
        self.assertEqual("run-1", rows[0]["run_id"])
        self.assertEqual(8768, rows[0]["port"])
        self.assertEqual(12345, rows[0]["pid"])
        self.assertFalse(rows[0]["stale"])
        update_active_runner(
            self.settings, port=8768, run_id="run-1", status="running"
        )
        rows = list_active_runners(self.settings)
        self.assertEqual("running", rows[0]["status"])
        stale = list_active_runners(self.settings, now=time.time() + 120.0)
        self.assertTrue(stale[0]["stale"])
        unregister_active_runner(self.settings, port=8768, run_id="other")
        self.assertEqual(1, len(list_active_runners(self.settings)))
        unregister_active_runner(self.settings, port=8768, run_id="run-1")
        self.assertEqual([], list_active_runners(self.settings))

    def test_stop_markers_and_startup_cleanup(self) -> None:
        account_marker = request_stop(self.settings, "test")
        self.assertTrue(account_marker.is_file())
        self.assertEqual("stop_file:test", pending_stop_reason(self.settings, "test"))
        clear_account_stop(self.settings, "test")
        self.assertIsNone(pending_stop_reason(self.settings, "test"))
        global_marker = request_stop(self.settings, None)
        self.assertTrue(global_marker.is_file())
        self.assertEqual("stop_file", pending_stop_reason(self.settings, "test"))
        global_marker.unlink()

    def test_runner_tool_status_and_stop(self) -> None:
        register_active_runner(
            self.settings,
            run_id="run-1",
            account="test",
            port=8768,
            pid=99,
            status="running",
        )
        out = io.StringIO()
        with mock.patch.object(runner_tool_cli, "ROOT", self.root), redirect_stdout(out):
            self.assertEqual(0, runner_tool_cli.main(["status"]))
        self.assertIn("test", out.getvalue())
        self.assertIn("8768", out.getvalue())
        out = io.StringIO()
        with mock.patch.object(runner_tool_cli, "ROOT", self.root), redirect_stdout(out):
            self.assertEqual(0, runner_tool_cli.main(["stop", "test"]))
        _global, account_marker = stop_paths(self.settings, "test")
        self.assertTrue(account_marker.is_file())
        self.assertIn("stop requested", out.getvalue())


class PortConflictTest(unittest.IsolatedAsyncioTestCase):
    async def test_connect_reports_port_in_use_fast(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = sock.getsockname()[1]
        try:
            client = IQClient(host="127.0.0.1", port=port)
            started = time.monotonic()
            with self.assertRaises(PortInUse) as caught:
                await client.connect(timeout=3.0)
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertIn(str(port), str(caught.exception))
            with self.assertRaises(PortInUse):
                ensure_port_available("127.0.0.1", port)
        finally:
            sock.close()

    async def test_failed_connect_releases_port(self) -> None:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        client = IQClient(host="127.0.0.1", port=port)
        with self.assertRaises(NotConnected):
            await client.connect(timeout=0.1)
        rebind = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            rebind.bind(("127.0.0.1", port))
        finally:
            rebind.close()


class ExtensionControlTest(unittest.IsolatedAsyncioTestCase):
    def test_control_message_is_consumed(self) -> None:
        bridge = ExtensionBridge(port=8768)
        bridge._handle(json.dumps({"source": "IQ_CONTROL", "action": "stop"}))
        self.assertEqual("stop", bridge.take_control())
        self.assertIsNone(bridge.take_control())

    async def test_heartbeat_honours_stop_marker_and_extension_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = write_settings(Path(tmp))
            status = SimpleNamespace(events=[], heartbeat=lambda payload: None)
            import runner

            stop = runner.StopController()
            task = __import__("asyncio").create_task(
                runner._heartbeat_loop(
                    settings,
                    [],
                    status,
                    run_id="run-1",
                    stop=stop,
                )
            )
            try:
                request_stop(settings, "test")
                await __import__("asyncio").sleep(0.05)
                self.assertTrue(stop.event.is_set())
                self.assertEqual("stop_file:test", stop.reason)
            finally:
                task.cancel()
                with self.assertRaises(__import__("asyncio").CancelledError):
                    await task

            clear_account_stop(settings, "test")
            stop2 = runner.StopController()
            client = SimpleNamespace(take_control=lambda: "stop")
            task2 = __import__("asyncio").create_task(
                runner._heartbeat_loop(
                    settings,
                    [],
                    status,
                    run_id="run-2",
                    stop=stop2,
                    client=client,
                )
            )
            try:
                await __import__("asyncio").sleep(0.05)
                self.assertTrue(stop2.event.is_set())
                self.assertEqual("extension_stop", stop2.reason)
            finally:
                task2.cancel()
                with self.assertRaises(__import__("asyncio").CancelledError):
                    await task2


if __name__ == "__main__":
    unittest.main()
