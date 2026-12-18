"""Client side of the shared bridge daemon protocol."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from typing import Any, Callable, Deque, Mapping, Optional, Set

import websockets

from .errors import NotConnected
from .transport import (
    COMMAND_SOURCE,
    ExtensionBridge,
)

LOGGER = logging.getLogger("iqoption_api.runner_client")
RUNNER_SOURCE = "IQ_RUNNER"
RUNNER_EVENT_SOURCE = "IQ_RUNNER_EVENT"
RUNNER_RESULT_SOURCE = "IQ_RUNNER_RESULT"
RUNNER_CONTROL_SOURCE = "IQ_RUNNER_CONTROL"


class CoordinatorProxy:
    """Async client for the daemon-hosted account coordinator."""

    def __init__(self, bridge: "RunnerBridgeClient") -> None:
        self.bridge = bridge

    async def call(self, op: str, *, timeout: float = 8.0, **fields: Any) -> Any:
        message = {"op": str(op), **fields}
        return await self.bridge._request("coordinator", message, timeout=timeout)

    async def reset_ladder(self, reason: str = "graceful_shutdown") -> Optional[dict]:
        return await self.call("reset_ladder", reason=str(reason))

    async def start_run(
        self,
        *,
        run_id: str,
        reason: str = "startup_reset",
        timeout: float = 8.0,
    ) -> Optional[dict]:
        result = await self.call(
            "start_run",
            timeout=timeout,
            run_id=str(run_id),
            reason=str(reason),
        )
        return dict(result) if isinstance(result, Mapping) else None

    async def configure(
        self,
        *,
        settings_path: str,
        settings_hash: str,
        account_settings_hash: Optional[str] = None,
        timeout: float = 8.0,
    ) -> Optional[dict]:
        fields: dict[str, Any] = {
            "settings_path": str(settings_path),
            "settings_hash": str(settings_hash),
        }
        if account_settings_hash is not None:
            fields["account_settings_hash"] = str(account_settings_hash)
        result = await self.call("configure", timeout=timeout, **fields)
        return dict(result) if isinstance(result, Mapping) else None

    async def state(self, symbol: Optional[str] = None) -> Optional[dict]:
        result = await self.call("state", symbol=symbol)
        if not isinstance(result, Mapping):
            return None
        return dict(result)

    async def risk_state(self, symbol: str) -> Optional[dict]:
        result = await self.state(symbol)
        if not isinstance(result, Mapping):
            return None
        state = result.get("risk") or result.get("state")
        return dict(state) if isinstance(state, Mapping) else None

    async def snapshot(self, symbol: Optional[str] = None) -> Optional[dict]:
        result = await self.call("snapshot", symbol=symbol)
        if not isinstance(result, Mapping):
            return None
        snap = result.get("snapshot")
        return dict(snap) if isinstance(snap, Mapping) else None

    async def admit_order(self, **fields: Any) -> Optional[dict]:
        result = await self.call("admit", **fields)
        return dict(result) if isinstance(result, Mapping) else None

    async def cancel_order(self, token: str) -> Optional[dict]:
        result = await self.call("cancel", token=token)
        return dict(result) if isinstance(result, Mapping) else None

    async def confirm_order(self, token: str, **fields: Any) -> Optional[dict]:
        result = await self.call("confirm", token=token, **fields)
        return dict(result) if isinstance(result, Mapping) else None

    async def register_open(self, **fields: Any) -> Optional[dict]:
        result = await self.call("register_open", **fields)
        return dict(result) if isinstance(result, Mapping) else None

    async def settle_order(self, token: str, **fields: Any) -> Optional[dict]:
        result = await self.call("settle", token=token, **fields)
        return dict(result) if isinstance(result, Mapping) else None

    async def unresolved_order(
        self, token: Optional[str], **fields: Any
    ) -> Optional[dict]:
        result = await self.call("unresolved", token=token, **fields)
        return dict(result) if isinstance(result, Mapping) else None

    async def halt(
        self,
        reason: str,
        *,
        scope: str = "account",
        symbol: Optional[str] = None,
        source: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> Optional[dict]:
        fields: dict[str, Any] = {
            "reason": reason,
            "scope": scope,
            "symbol": symbol,
        }
        if source is not None:
            fields["source"] = str(source)
        if run_id is not None:
            fields["run_id"] = str(run_id)
        result = await self.call("halt", **fields)
        return dict(result) if isinstance(result, Mapping) else None

    async def journal(self, event: str, payload: Mapping[str, Any]) -> bool:
        result = await self.call(
            "journal", event=str(event), payload=dict(payload)
        )
        return bool(isinstance(result, Mapping) and result.get("ok"))

    async def settle_hypothetical(
        self, symbol: str, outcome: Any
    ) -> Optional[dict]:
        result = await self.call(
            "settle_hypothetical", symbol=str(symbol), outcome=outcome
        )
        return dict(result) if isinstance(result, Mapping) else None


class RunnerBridgeClient:
    """A runner-side facade with the same API shape as ExtensionBridge."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8766,
        run_id: str = "runner",
        subscriptions: Optional[Set[int]] = None,
        all_frames: bool = True,
        frame_log: Optional[Any] = None,
        frame_sink: Optional[Callable[[Mapping[str, Any]], None]] = None,
        on_raw: Optional[Any] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.run_id = str(run_id)
        self.subscriptions = set(int(x) for x in (subscriptions or set()))
        self.all_frames = bool(all_frames or not self.subscriptions)
        self._frame_log_path = str(frame_log) if frame_log else None
        sink = frame_sink
        if sink is None and frame_log:
            sink = self._write_frame
        self._inner = ExtensionBridge(host=host, port=port, sink=sink)
        self._ws: Any = None
        self._recv_task: Optional[asyncio.Task] = None
        self._send_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future] = {}
        self._next_request = 0
        self._extension_clients = 0
        self._connected = asyncio.Event()
        self._control: Deque[str] = deque()
        self._closed = False
        self._on_raw = on_raw
        self._token = object()
        self.coordinator_available = False
        self.latest_coordinator_state: Optional[dict] = None
        self.coordinator = CoordinatorProxy(self)

    # -- ExtensionBridge-compatible surface -------------------------------

    @property
    def clients(self) -> set:
        return self._inner.clients

    @property
    def frames(self) -> Any:
        return self._inner.frames

    @property
    def acks(self) -> int:
        return self._inner.acks

    @property
    def last_ack(self) -> Optional[dict]:
        return self._inner.last_ack

    def add_sink(self, sink: Any) -> None:
        self._inner.add_sink(sink)

    def remove_sink(self, sink: Any) -> None:
        self._inner.remove_sink(sink)

    def cursor(self) -> int:
        return self._inner.cursor()

    def clear(self) -> None:
        self._inner.clear()

    def since(self, cursor: int) -> Any:
        return self._inner.since(cursor)

    def parsed_frames(self) -> list:
        return self._inner.parsed_frames()

    def time_sync_samples(self) -> list:
        return self._inner.time_sync_samples()

    def find_ack(self, action: str, **kwargs: Any) -> Optional[dict]:
        return self._inner.find_ack(action, **kwargs)

    def last_price(
        self, active_id: int, *, max_age: Optional[float] = None
    ) -> Optional[float]:
        return self._inner.last_price(active_id, max_age=max_age)

    async def wait_for(self, predicate: Any, **kwargs: Any) -> Any:
        return await self._inner.wait_for(predicate, **kwargs)

    def take_control(self) -> Optional[str]:
        if not self._control:
            return None
        return self._control.popleft()

    def _write_frame(self, envelope: Any) -> None:
        if not self._frame_log_path:
            return
        record = {
            "t": time.time(),
            "direction": envelope.get("direction"),
            "payload": envelope.get("payload"),
        }
        try:
            with open(
                self._frame_log_path, "a", encoding="utf-8", newline="\n"
            ) as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            LOGGER.exception("runner frame log failed")

    # -- daemon protocol ---------------------------------------------------

    async def connect(self, timeout: float = 10.0) -> None:
        self._ws = await websockets.connect(
            f"ws://{self.host}:{self.port}",
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
            open_timeout=float(timeout),
        )
        self._recv_task = asyncio.create_task(self._receive_loop())
        await self._send_message(
            {
                "source": RUNNER_SOURCE,
                "action": "hello",
                "run_id": self.run_id,
                "account": getattr(self, "account", ""),
                "pid": __import__("os").getpid(),
                "subscriptions": sorted(self.subscriptions),
                "all_frames": self.all_frames,
            }
        )
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=float(timeout))
        except asyncio.TimeoutError as exc:
            await self.close()
            raise NotConnected(
                f"the Chrome extension did not connect on port {self.port}. "
                "Is the IQ page open with the extension loaded?"
            ) from exc

    async def close(self) -> None:
        self._closed = True
        if self._recv_task is not None:
            self._recv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._recv_task
            self._recv_task = None
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
            self._ws = None
        self._inner.clients.clear()
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(NotConnected("bridge daemon disconnected"))
        self._pending.clear()

    async def _send_message(self, message: Mapping[str, Any]) -> None:
        if self._ws is None:
            raise NotConnected("bridge daemon is not connected")
        text = json.dumps(dict(message), ensure_ascii=False, default=str)
        async with self._send_lock:
            await self._ws.send(text)

    async def _request(
        self, action: str, fields: Mapping[str, Any], timeout: float = 8.0
    ) -> Any:
        self._next_request += 1
        request_id = self._next_request
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending[request_id] = future
        message = {
            "source": RUNNER_SOURCE,
            "action": action,
            "request_id": request_id,
            **dict(fields),
        }
        try:
            await self._send_message(message)
            return await asyncio.wait_for(future, timeout=float(timeout))
        except Exception:
            self._pending.pop(request_id, None)
            return None

    async def _receive_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            async for raw in ws:
                self._handle_raw(raw)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self._inner.clients.clear()
            self._connected.clear()

    def _handle_raw(self, raw: str) -> None:
        try:
            message = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if not isinstance(message, dict):
            return
        source = message.get("source")
        if source in (RUNNER_EVENT_SOURCE, "IQ_RUNNER_EVENT"):
            action = message.get("action")
            if "coordinator_available" in message:
                self.coordinator_available = bool(
                    message.get("coordinator_available")
                )
            if action in ("coordinator_state", "coordinator_update"):
                state = message.get("state") or message.get("snapshot")
                if isinstance(state, Mapping):
                    self.latest_coordinator_state = dict(state)
            if action in ("hello", "bridge_status"):
                count = int(message.get("extension_clients") or 0)
                self._extension_clients = max(0, count)
                if count > 0:
                    self._inner.clients.add(self._token)
                    self._connected.set()
                else:
                    self._inner.clients.discard(self._token)
            if action == "control":
                control = str(
                    message.get("control") or message.get("action_value") or ""
                ).strip().lower()
                if control:
                    self._control.append(control)
            return
        if source == RUNNER_RESULT_SOURCE:
            request_id = message.get("request_id")
            future = self._pending.pop(request_id, None)
            if future is not None and not future.done():
                if message.get("error"):
                    future.set_exception(RuntimeError(str(message.get("error"))))
                else:
                    future.set_result(message.get("result"))
            return
        if source == RUNNER_CONTROL_SOURCE:
            action = str(
                message.get("action") or message.get("control") or ""
            ).strip().lower()
            if action:
                self._control.append(action)
            return
        # Forwarded extension envelope (IQ_CAPTURE / IQ_ACK / ...).
        self._inner._handle(raw)
        if callable(self._on_raw):
            try:
                self._on_raw(raw)
            except Exception:
                pass

    # -- outbound commands/inspection -------------------------------------

    async def send_one(
        self,
        message: Mapping[str, Any],
        *,
        active_id: Optional[int] = None,
        client_id: Optional[int] = None,
    ) -> int:
        try:
            result = await self._request(
                "send_one",
                {
                    "message": dict(message),
                    "active_id": active_id,
                    "client_id": client_id,
                },
            )
        except Exception:
            result = None
        return int(result or 0)

    async def send_all(self, message: Mapping[str, Any]) -> int:
        try:
            result = await self._request("broadcast", {"message": dict(message)})
        except Exception:
            result = None
        return int(result or 0)

    async def send_frame(
        self,
        frame: Mapping[str, Any],
        *,
        active_id: Optional[int] = None,
        client_id: Optional[int] = None,
    ) -> int:
        return await self.send_one(
            {
                "source": COMMAND_SOURCE,
                "action": "send",
                "frame": frame,
                "id": 1,
            },
            active_id=active_id,
            client_id=client_id,
        )

    async def publish_status(self, payload: Mapping[str, Any]) -> int:
        try:
            result = await self._request("publish_status", {"status": dict(payload)})
        except Exception:
            result = None
        return int(result or 0)

    async def daemon_status(self) -> Optional[dict]:
        result = await self._request("daemon_status", {})
        return dict(result) if isinstance(result, Mapping) else None

    async def wait_for_client(self, timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout)
        while loop.time() < deadline:
            if self._extension_clients > 0:
                return True
            await asyncio.sleep(0.05)
        return False
