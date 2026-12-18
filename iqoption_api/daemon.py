"""Shared bridge daemon and router for one account/bridge port.

One daemon owns ``ws://127.0.0.1:<port>`` and accepts:

* Chrome extension tabs as before (raw capture/status/control envelopes);
* runner/tool clients that speak the small ``IQ_RUNNER`` protocol.

Extension frames are kept in the daemon's frame memory for commands and are
fanned out to every interested runner.  Tick frames are filtered by each
runner's ``active_id`` subscriptions; account/response frames are delivered to
every runner.  Commands are routed to exactly one extension tab using the
existing owner-of-active_id routing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, Mapping, Optional

import websockets

from . import protocol
from .ticks import (
    DEDUPE_AT_WINDOW_SECONDS,
    DEDUPE_FALLBACK_WINDOW_SECONDS,
    TickFeed,
)
from .transport import (
    ACK_SOURCE,
    CAPTURE_SOURCE,
    CONTROL_SOURCE,
    STATUS_SOURCE,
    SYSTEM_STATUS_SOURCE,
    ExtensionBridge,
    payload_dict,
)

LOGGER = logging.getLogger("iqoption_api.daemon")

RUNNER_SOURCE = "IQ_RUNNER"
RUNNER_EVENT_SOURCE = "IQ_RUNNER_EVENT"
RUNNER_RESULT_SOURCE = "IQ_RUNNER_RESULT"
RUNNER_CONTROL_SOURCE = "IQ_RUNNER_CONTROL"
DAEMON_CONTROL_SOURCE = "IQ_DAEMON_CONTROL"


class BridgeDaemon(ExtensionBridge):
    """One-port daemon: extension tabs + many subscribing runner clients."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8766) -> None:
        super().__init__(host=host, port=port)
        self.runners: Dict[Any, Dict[str, Any]] = {}
        self.runner_statuses: Dict[str, Dict[str, Any]] = {}
        self._runner_status_bases: Dict[str, Dict[str, Any]] = {}
        self.last_combined_status: Optional[Dict[str, Any]] = None
        self.last_daemon_status: Optional[Dict[str, Any]] = None
        self.duplicates = 0
        self._seen_frames: Dict[int, "OrderedDict[tuple, float]"] = {}
        #: Called for every decoded inbound capture payload ``(data, received_at)``.
        self.tick_handler: Optional[Callable[[Mapping[str, Any], float], None]] = None
        #: Async coordinator request handler ``(op, fields, runner_state)``.
        self.coordinator_handler: Optional[
            Callable[[str, Mapping[str, Any], Mapping[str, Any]], Any]
        ] = None
        #: Returns a JSON-able daemon status document (collection/coordinator).
        self.daemon_status_provider: Optional[Callable[[], Mapping[str, Any]]] = None
        #: Called when the extension sends an ``IQ_CONTROL`` action.
        self.control_handler: Optional[Callable[[str], Any]] = None
        self.stop_event: Optional[asyncio.Event] = None
        self.account: str = ""
        self.pid: int = 0

    # -- duplicate broker tick frames -------------------------------------

    def _is_duplicate_tick(
        self, active_id: int, message: Mapping[str, Any], now: float
    ) -> bool:
        identity = TickFeed._frame_identity(active_id, message)
        window = (
            DEDUPE_AT_WINDOW_SECONDS
            if identity[0] == "at"
            else DEDUPE_FALLBACK_WINDOW_SECONDS
        )
        seen = self._seen_frames.setdefault(active_id, OrderedDict())
        cutoff = now - max(DEDUPE_AT_WINDOW_SECONDS, DEDUPE_FALLBACK_WINDOW_SECONDS)
        while seen:
            first_key, first_seen = next(iter(seen.items()))
            if first_seen < cutoff:
                seen.popitem(last=False)
            else:
                break
        previous = seen.get(identity)
        if previous is not None and now - float(previous) <= window:
            seen[identity] = now
            seen.move_to_end(identity)
            return True
        seen[identity] = now
        seen.move_to_end(identity)
        return False

    # -- lifecycle ---------------------------------------------------------

    async def serve(self, *, stop: Optional[asyncio.Event] = None) -> None:
        stop_event = stop or self.stop_event or asyncio.Event()
        self.stop_event = stop_event

        async def handler(websocket: Any) -> None:
            try:
                first_raw = await asyncio.wait_for(websocket.recv(), timeout=0.5)
            except asyncio.TimeoutError:
                # The extension socket sends no handshake: it forwards frames
                # when the page produces them. Register it as an extension tab
                # after the short runner-hello probe window.
                await self._extension_loop(websocket, None)
                return
            except Exception:
                return
            try:
                envelope = json.loads(first_raw)
            except (TypeError, json.JSONDecodeError):
                envelope = None
            if isinstance(envelope, Mapping):
                source = envelope.get("source")
                if source == RUNNER_SOURCE:
                    await self._runner_loop(websocket, envelope, first_raw)
                    return
                if source == DAEMON_CONTROL_SOURCE:
                    action = str(envelope.get("action") or "").strip().lower()
                    if action in ("stop", "shutdown"):
                        stop_event.set()
                    try:
                        await websocket.send(
                            json.dumps(
                                {
                                    "source": DAEMON_CONTROL_SOURCE,
                                    "ok": True,
                                    "action": action,
                                }
                            )
                        )
                        await websocket.close()
                    except Exception:
                        pass
                    return
            await self._extension_loop(websocket, first_raw)

        async with websockets.serve(
            handler,
            self.host,
            self.port,
            ping_interval=20,
            ping_timeout=20,
            max_size=8 * 1024 * 1024,
        ):
            LOGGER.info("bridge daemon listening on ws://%s:%d", self.host, self.port)
            try:
                await stop_event.wait()
            finally:
                for websocket in list(self.clients):
                    try:
                        await websocket.close()
                    except Exception:
                        pass
                for websocket in list(self.runners):
                    try:
                        await websocket.close()
                    except Exception:
                        pass

    async def _extension_loop(self, websocket: Any, first: Optional[str]) -> None:
        self._client_seq += 1
        client_id = self._client_seq
        self.clients.add(websocket)
        self.client_ids[websocket] = client_id
        self.client_last_frame[client_id] = time.time()
        LOGGER.info(
            "extension connected (client=%d, %d total)", client_id, len(self.clients)
        )
        await self._broadcast_runner_event()
        if self.last_combined_status is not None and self.clients:
            try:
                await self.publish_status(self.last_combined_status)
            except Exception:
                pass
        if self.last_daemon_status is not None and self.clients:
            try:
                await self.publish_status(self.last_daemon_status)
            except Exception:
                pass
        try:
            if first is not None:
                await self._extension_raw(first, client_id=client_id)
            async for raw in websocket:
                await self._extension_raw(raw, client_id=client_id)
        except websockets.ConnectionClosed:
            pass
        finally:
            self._drop_extension(websocket, client_id)

    def _drop_extension(self, websocket: Any, client_id: int) -> None:
        self.clients.discard(websocket)
        self.client_ids.pop(websocket, None)
        self.client_last_frame.pop(client_id, None)
        self.client_status.pop(client_id, None)
        self._page_socket_previous.pop(client_id, None)
        self._page_stale_warned.pop(client_id, None)
        for active_id, clients in list(self.active_clients.items()):
            clients.pop(client_id, None)
            if not clients:
                self.active_clients.pop(active_id, None)
                if self.owner_of.get(active_id) == client_id:
                    self.owner_of.pop(active_id, None)
                continue
            if self.owner_of.get(active_id) == client_id:
                connected = set(self.client_ids.values())
                available = {
                    cid: seen for cid, seen in clients.items() if cid in connected
                }
                if available:
                    self.owner_of[active_id] = max(
                        available, key=lambda cid: available[cid]
                    )
                else:
                    self.owner_of.pop(active_id, None)
        for active_id, owner in list(self.owner_of.items()):
            if owner == client_id:
                self.owner_of.pop(active_id, None)
        LOGGER.info(
            "extension disconnected (client=%d, %d total)",
            client_id,
            len(self.clients),
        )
        try:
            asyncio.get_running_loop().create_task(self._broadcast_runner_event())
        except RuntimeError:
            pass

    async def _extension_raw(self, raw: str, *, client_id: int) -> None:
        try:
            envelope = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return
        if not isinstance(envelope, dict):
            return
        self._handle(raw, client_id=client_id)
        source = envelope.get("source")
        if source == CONTROL_SOURCE:
            action = self.control_requested
            if action:
                self.control_requested = None
                handler = self.control_handler
                if callable(handler):
                    try:
                        result = handler(action)
                        if asyncio.iscoroutine(result):
                            await result
                    except Exception:
                        LOGGER.exception("daemon control handler failed")
                await self._broadcast_runner_control(action)
            return
        if source == ACK_SOURCE:
            await self._fanout(raw, active_id=None)
            return
        if source == STATUS_SOURCE:
            return
        if source != CAPTURE_SOURCE:
            return
        data = payload_dict(envelope)
        active_id: Optional[int] = None
        received_at = time.time()
        if data is not None:
            active_id = protocol.parse_tick_active_id(data)
            if data.get("name") == "candle-generated":
                message = data.get("msg")
                if active_id is not None and isinstance(message, Mapping):
                    if self._is_duplicate_tick(active_id, message, received_at):
                        self.duplicates += 1
                    if self.tick_handler is not None:
                        try:
                            self.tick_handler(data, received_at)
                        except Exception:
                            LOGGER.exception("daemon tick handler failed")
        if str(envelope.get("direction")) == "in":
            await self._fanout(raw, active_id=active_id)
        else:
            # Outbound page frames are useful for capture/inspect, not ticks.
            await self._fanout(raw, active_id=None)

    async def _fanout(self, raw: str, *, active_id: Optional[int]) -> None:
        for websocket, state in list(self.runners.items()):
            if active_id is not None and not bool(state.get("all_frames")):
                subs = state.get("subscriptions") or set()
                if int(active_id) not in subs:
                    continue
            try:
                await websocket.send(raw)
            except Exception:
                self.runners.pop(websocket, None)

    async def broadcast_runner_event(self, payload: Mapping[str, Any]) -> None:
        message = {"source": RUNNER_EVENT_SOURCE, **dict(payload)}
        text = json.dumps(message)
        for websocket in list(self.runners):
            try:
                await websocket.send(text)
            except Exception:
                self.runners.pop(websocket, None)

    async def _broadcast_runner_event(self) -> None:
        await self.broadcast_runner_event(
            {
                "action": "bridge_status",
                "extension_clients": len(self.clients),
                "daemon": self._status_document(),
            }
        )

    async def _broadcast_runner_control(self, action: str) -> None:
        await self.broadcast_runner_event(
            {"action": "control", "control": str(action)}
        )

    def _status_document(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "pid": self.pid,
            "port": self.port,
            "host": self.host,
            "account": self.account,
            "extension_clients": len(self.clients),
            "runners": len(self.runners),
            "duplicate_frames": self.duplicates,
        }
        provider = self.daemon_status_provider
        if callable(provider):
            try:
                extra = dict(provider() or {})
                payload.update(extra)
            except Exception:
                LOGGER.exception("daemon status provider failed")
        return payload

    def _runner_summary(self, status: Mapping[str, Any]) -> Dict[str, Any]:
        return {
            "run_id": status.get("run_id"),
            "account_name": status.get("account_name"),
            "pid": status.get("pid"),
            "port": status.get("port"),
            "mode": status.get("mode"),
            "signal_set": status.get("signal_set"),
            "stake_mode": status.get("stake_mode"),
            "lane_set": status.get("lane_set_name") or status.get("lane_set"),
            "lane_set_path": status.get("lane_set_path"),
            "lane_set_sha256": status.get("lane_set_sha256"),
            "lane_selection_source": status.get("lane_selection_source"),
            "excluded_lanes": list(status.get("excluded_lanes") or []),
            "lanes": list(
                status.get("lanes_selected")
                or [
                    lane.get("symbol")
                    for lane in (status.get("lanes") or [])
                    if isinstance(lane, Mapping)
                ]
            ),
            "trading_lanes": [
                lane.get("symbol")
                for lane in (status.get("lanes") or [])
                if isinstance(lane, Mapping) and not lane.get("collect_only")
            ],
            "collect_only_lanes": [
                item.get("symbol")
                for item in (status.get("collectors") or [])
                if isinstance(item, Mapping)
            ],
            "status": status.get("status"),
            "state": status.get("state"),
            "halted": bool(status.get("halted")),
            "halt_reason": status.get("halt_reason"),
            "halt_scope": status.get("halt_scope"),
            "halt_source": status.get("halt_source"),
            "halt_run_id": status.get("halt_run_id"),
            "halted_at": status.get("halted_at"),
            "started_at": status.get("started_at"),
            "updated_at": status.get("updated_at"),
            "counts": dict(status.get("counts") or {}),
        }

    def _combine_status(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        combined = dict(payload)
        daemon_doc = self._status_document()
        combined["daemon"] = daemon_doc
        combined["daemon_collection"] = daemon_doc.get("collection")
        combined["runner_runs"] = [
            self._runner_summary(status)
            for _rid, status in sorted(self.runner_statuses.items())
        ]
        combined["runner_count"] = len(self.runner_statuses)
        combined["lane_sets"] = sorted(
            {
                str(row.get("lane_set"))
                for row in combined["runner_runs"]
                if row.get("lane_set")
            }
        )
        combined["halted"] = bool(
            payload.get("halted")
            or any(bool(row.get("halted")) for row in combined["runner_runs"])
            or bool((daemon_doc.get("coordinator") or {}).get("halted"))
        )
        combined["updated_at"] = time.time()
        return combined

    async def publish_status(self, payload: Mapping[str, Any]) -> int:
        """Send operator status to extensions without letting one stale tab block."""

        message = {
            "source": SYSTEM_STATUS_SOURCE,
            "status": dict(payload),
        }
        try:
            text = json.dumps(message, ensure_ascii=False, default=str)
        except Exception:
            LOGGER.exception("status serialization failed")
            return 0
        sent = 0
        for websocket in list(self.clients):
            try:
                await asyncio.wait_for(websocket.send(text), timeout=1.0)
                sent += 1
            except Exception:
                self.clients.discard(websocket)
                self.client_ids.pop(websocket, None)
        return sent

    def _daemon_heartbeat_payload(self) -> Dict[str, Any]:
        daemon_doc = self._status_document()
        runner_runs = [
            self._runner_summary(status)
            for _rid, status in sorted(self.runner_statuses.items())
        ]
        return {
            "schema_version": 1,
            "daemon_only": True,
            "status": "running" if self.runners else "idle",
            "updated_at": time.time(),
            "daemon": daemon_doc,
            "daemon_collection": daemon_doc.get("collection"),
            "runner_runs": runner_runs,
            "runner_count": len(runner_runs),
            "lane_sets": sorted(
                {
                    str(row.get("lane_set"))
                    for row in runner_runs
                    if row.get("lane_set")
                }
            ),
            "halted": bool((daemon_doc.get("coordinator") or {}).get("halted")),
        }

    async def publish_daemon_heartbeat(self) -> int:
        payload = self._daemon_heartbeat_payload()
        self.last_daemon_status = payload
        if not self.clients:
            return 0
        return await self.publish_status(payload)

    async def refresh_combined_status(self) -> int:
        if not self._runner_status_bases:
            return await self.publish_daemon_heartbeat()
        latest = max(
            self._runner_status_bases.items(),
            key=lambda item: float(item[1].get("published_at") or 0.0),
        )[1]
        combined = self._combine_status(latest)
        self.last_combined_status = combined
        if not self.clients:
            return 0
        return await self.publish_status(combined)

    # -- runner protocol ---------------------------------------------------

    async def _runner_loop(
        self, websocket: Any, first: Mapping[str, Any], first_raw: Optional[str] = None
    ) -> None:
        state: Dict[str, Any] = {
            "run_id": str(first.get("run_id") or ""),
            "account": str(first.get("account") or ""),
            "pid": first.get("pid"),
            "subscriptions": set(int(x) for x in (first.get("subscriptions") or [])),
            "all_frames": bool(first.get("all_frames", True)),
            "connected_at": time.time(),
        }
        if not state["all_frames"] and not state["subscriptions"]:
            state["all_frames"] = True
        self.runners[websocket] = state
        await websocket.send(
            json.dumps(
                {
                    "source": RUNNER_EVENT_SOURCE,
                    "action": "hello",
                    "extension_clients": len(self.clients),
                    "coordinator_available": self.coordinator_handler is not None,
                    "daemon": self._status_document(),
                }
            )
        )
        await self._broadcast_runner_event()
        try:
            if first_raw is not None:
                await self._runner_message(websocket, state, first)
            async for raw in websocket:
                try:
                    message = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                if isinstance(message, dict):
                    await self._runner_message(websocket, state, message)
        except websockets.ConnectionClosed:
            pass
        finally:
            self.runners.pop(websocket, None)
            try:
                await self._broadcast_runner_event()
            except Exception:
                pass

    async def _runner_message(
        self,
        websocket: Any,
        state: Dict[str, Any],
        message: Mapping[str, Any],
    ) -> None:
        if message.get("source") != RUNNER_SOURCE:
            return
        action = str(message.get("action") or "")
        if action == "hello":
            state["run_id"] = str(message.get("run_id") or state.get("run_id") or "")
            state["account"] = str(
                message.get("account") or state.get("account") or ""
            )
            state["pid"] = message.get("pid", state.get("pid"))
            state["subscriptions"] = set(
                int(x)
                for x in (
                    message.get("subscriptions")
                    or state.get("subscriptions")
                    or []
                )
            )
            state["all_frames"] = bool(
                message.get("all_frames", state.get("all_frames", True))
            )
            if not state["all_frames"] and not state["subscriptions"]:
                state["all_frames"] = True
            try:
                await websocket.send(
                    json.dumps(
                        {
                            "source": RUNNER_EVENT_SOURCE,
                            "action": "hello",
                            "extension_clients": len(self.clients),
                            "coordinator_available": self.coordinator_handler
                            is not None,
                            "daemon": self._status_document(),
                        }
                    )
                )
            except Exception:
                pass
            return
        if action == "subscribe":
            state["subscriptions"] = set(
                int(x) for x in (message.get("subscriptions") or [])
            )
            state["all_frames"] = bool(message.get("all_frames", False))
            if not state["all_frames"] and not state["subscriptions"]:
                state["all_frames"] = True
            return
        request_id = message.get("request_id")
        result: Any = None
        error: Optional[str] = None
        try:
            if action == "send_one":
                result = await self.send_one(
                    message.get("message") or {},
                    active_id=message.get("active_id"),
                    client_id=message.get("client_id"),
                )
            elif action == "broadcast":
                result = await self.send_all(message.get("message") or {})
            elif action == "publish_status":
                payload = dict(message.get("status") or {})
                run_id = str(
                    state.get("run_id")
                    or message.get("run_id")
                    or payload.get("run_id")
                    or ""
                )
                payload["run_id"] = run_id or payload.get("run_id")
                payload["published_at"] = time.time()
                if run_id:
                    self.runner_statuses[run_id] = payload
                    self._runner_status_bases[run_id] = payload
                combined = self._combine_status(payload)
                self.last_combined_status = combined
                result = await self.publish_status(combined)
            elif action in (
                "coordinator",
                "coordinator_request",
            ) or action.startswith("coordinator_"):
                handler = self.coordinator_handler
                if handler is None:
                    error = "coordinator unavailable"
                else:
                    if action.startswith("coordinator_"):
                        op = action[len("coordinator_") :]
                        fields = dict(message)
                    else:
                        op = str(
                            message.get("op")
                            or message.get("coordinator_action")
                            or ""
                        )
                        fields = dict(message)
                    result = handler(op, fields, dict(state))
                    if asyncio.iscoroutine(result):
                        result = await result
            elif action == "daemon_status":
                result = self._status_document()
            else:
                error = f"unknown runner action {action!r}"
        except Exception as exc:  # pragma: no cover - defensive
            LOGGER.exception("runner request failed: %s", action)
            error = str(exc)
        if request_id is not None:
            response: Dict[str, Any] = {
                "source": RUNNER_RESULT_SOURCE,
                "request_id": request_id,
                "result": result,
            }
            if error:
                response["error"] = error
            try:
                await websocket.send(json.dumps(response, default=str))
            except Exception:
                pass
