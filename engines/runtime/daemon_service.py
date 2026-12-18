"""Daemon-hosted account coordinator, canonical tick collector, and lifecycle.

The bridge daemon process loads the same account settings as runner clients.
It owns:

* the single extension WebSocket on the account's bridge port;
* a per-asset canonical tick collector under ``data/ticks``;
* an :class:`AccountCoordinator` shared by every runner on that account/port;
* the multi-run daemon registry and ``tools bridge stop`` marker.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from engines.contracts import TickData
from engines.market.assets import AssetRegistry, default_registry_path
from engines.runtime.coordinator import AccountCoordinator
from engines.runtime.runner_control import request_stop
from engines.storage.ticks import TickStore
from iqoption_api.daemon import BridgeDaemon
from iqoption_api.ticks import (
    DEDUPE_AT_WINDOW_SECONDS,
    DEDUPE_FALLBACK_WINDOW_SECONDS,
    STALE_AFTER_SECONDS,
    TickFeed,
    parse_candle_tick,
)
from settings import Settings, SettingsError, load_settings

LOGGER = logging.getLogger("iqoption_bot.daemon")

DAEMON_STALE_SECONDS = 15.0
ASSET_LEASE_STALE_SECONDS = 6.0
ASSET_FRAME_STALE_SECONDS = 5.0
ASSET_LEASE_WRITE_INTERVAL = 0.5


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def daemon_dir(settings: Any) -> Path:
    root = Path(getattr(getattr(settings, "storage", None), "data_root", "") or "data")
    return root / "trade" / "daemons"


def daemon_registry_path(settings: Any, port: int) -> Path:
    return daemon_dir(settings) / f"{int(port)}.json"


def daemon_stop_path(settings: Any, port: int) -> Path:
    return daemon_dir(settings) / f"{int(port)}.stop"


def daemon_log_path(settings: Any, port: int) -> Path:
    return daemon_dir(settings) / f"{int(port)}.log"


def asset_lease_dir(settings: Any) -> Path:
    root = Path(getattr(getattr(settings, "storage", None), "data_root", "") or "data")
    return root / "trade" / "asset-collectors"


def port_listening(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((str(host), int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _atomic_write(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(
        json.dumps(dict(payload), indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    # Windows can reject os.replace with a sharing violation when another
    # process/thread is reading the destination JSON at that instant (for
    # example ensure_daemon probing the registry, or status reading leases).
    # Retry briefly and clean up the temporary file on final failure so a
    # transient read race cannot kill the daemon heartbeat or tick writer.
    last_error: Optional[BaseException] = None
    for attempt in range(8):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.01 * (attempt + 1))
        except OSError as exc:
            last_error = exc
            break
    try:
        tmp.unlink()
    except OSError:
        pass
    if last_error is not None:
        raise last_error


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _pid_alive(pid: Any) -> bool:
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return False
    if number <= 0:
        return False
    if os.name == "nt":
        try:
            result = subprocess.run(
                ["tasklist", "/FI", f"PID eq {number}", "/NH"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return str(number) in (result.stdout or "")
        except Exception:
            return True
    try:
        os.kill(number, 0)
        return True
    except OSError:
        return False


def list_daemons(settings: Any, *, now: Optional[float] = None) -> List[Dict[str, Any]]:
    moment = time.time() if now is None else float(now)
    root = daemon_dir(settings)
    if not root.is_dir():
        return []
    rows: List[Dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        payload = _read_json(path)
        if not payload:
            continue
        updated = payload.get("updated_at")
        age = None
        if isinstance(updated, (int, float)) and not isinstance(updated, bool):
            age = round(max(0.0, moment - float(updated)), 1)
        payload["registry_path"] = str(path)
        payload["age_seconds"] = age
        payload["stale"] = bool(
            age is None or age > DAEMON_STALE_SECONDS or not _pid_alive(payload.get("pid"))
        )
        rows.append(payload)
    return rows


def _wait_daemon_ready(
    settings: Any,
    *,
    host: str,
    port: int,
    process: Optional[subprocess.Popen] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    loop_deadline = time.time() + float(timeout)
    registry = daemon_registry_path(settings, port)
    log_path = daemon_log_path(settings, port)
    while time.time() < loop_deadline:
        row = _read_json(registry)
        if row and port_listening(host, port, timeout=0.15):
            if row.get("pid") and _pid_alive(row.get("pid")):
                return row
        if process is not None and process.poll() is not None:
            tail = ""
            try:
                if log_path.is_file():
                    tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
            except OSError:
                pass
            raise RuntimeError(
                f"bridge daemon exited with code {process.returncode}: {tail.strip()}"
            )
        time.sleep(0.1)
    row = _read_json(registry)
    if row and _pid_alive(row.get("pid")) and port_listening(host, port, timeout=0.2):
        return row
    tail = ""
    try:
        if log_path.is_file():
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-1200:]
    except OSError:
        pass
    raise RuntimeError(
        f"bridge daemon did not become ready on {host}:{port}: {tail.strip()}"
    )


def ensure_daemon(
    settings: Any,
    *,
    settings_path: Optional[Path | str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Return the running daemon for this account/port, auto-starting it."""

    host = str(getattr(getattr(settings, "bridge", None), "host", "127.0.0.1"))
    port = int(getattr(getattr(settings, "bridge", None), "port", 8766))
    account = str(getattr(settings, "account_name", "") or "")
    registry = daemon_registry_path(settings, port)
    if port_listening(host, port, timeout=0.2):
        row = _read_json(registry)
        if row and _pid_alive(row.get("pid")):
            return row
        raise SettingsError(
            f"bridge port {port} on {host} is already in use by another process "
            "that is not a managed IQ Option daemon"
        )
    stop_marker = daemon_stop_path(settings, port)
    try:
        stop_marker.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
    source_path = Path(
        settings_path
        or getattr(settings, "source_path", "")
        or Path(getattr(settings, "repo_root", ".")) / "settings.json"
    )
    if not source_path.is_absolute():
        source_path = Path(getattr(settings, "repo_root", ".")) / source_path
    repo_root = Path(getattr(settings, "repo_root", source_path.parent))
    code_root = Path(__file__).resolve().parents[2]
    log_path = daemon_log_path(settings, port)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_handle = log_path.open("a", encoding="utf-8")
    command = [
        sys.executable,
        str(code_root / "bridge_daemon.py"),
        "--settings",
        str(source_path),
        "--repo-root",
        str(repo_root),
        "--account",
        account,
        "--host",
        host,
        "--port",
        str(port),
    ]
    creationflags = 0
    startupinfo = None
    if os.name == "nt":
        # Do not combine DETACHED_PROCESS with CREATE_NO_WINDOW: Windows
        # ignores CREATE_NO_WINDOW in that combination and opens a blank
        # console window. CREATE_NO_WINDOW alone keeps the daemon windowless
        # while CREATE_NEW_PROCESS_GROUP detaches it from the runner's Ctrl+C.
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
        startupinfo.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
    try:
        process = subprocess.Popen(
            command,
            cwd=str(code_root),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            close_fds=True,
            creationflags=creationflags,
            startupinfo=startupinfo,
            start_new_session=(os.name != "nt"),
        )
    finally:
        log_handle.close()
    return _wait_daemon_ready(
        settings,
        host=host,
        port=port,
        process=process,
        timeout=timeout,
    )


def stop_daemons(
    settings: Any,
    *,
    account: Optional[str] = None,
    timeout: float = 10.0,
) -> List[Dict[str, Any]]:
    rows = [
        row
        for row in list_daemons(settings)
        if account is None or str(row.get("account") or "") == str(account)
    ]
    stopped: List[Dict[str, Any]] = []
    for row in rows:
        port = int(row.get("port") or 0)
        marker = daemon_stop_path(settings, port)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            f"requested_at={time.time():.3f}\naccount={row.get('account')}\n",
            encoding="utf-8",
        )
        deadline = time.time() + float(timeout)
        while time.time() < deadline:
            alive = _pid_alive(row.get("pid")) and port_listening(
                str(row.get("host") or "127.0.0.1"), port, timeout=0.15
            )
            if not alive:
                break
            time.sleep(0.1)
        stopped.append({**row, "stopped": not _pid_alive(row.get("pid"))})
        try:
            marker.unlink()
        except OSError:
            pass
    return stopped


# ---------------------------------------------------------------------------
# per-asset canonical collection lease + writer
# ---------------------------------------------------------------------------


class AssetCollectionLease:
    """One file under data/trade/asset-collectors per asset symbol.

    A daemon claims an asset only when it actually receives that asset's ticks.
    The file's ``updated_at``/``last_frame_at`` is refreshed while frames keep
    arriving; if that daemon goes quiet or dies, another account daemon seeing
    the same asset takes over after the stale window.
    """

    def __init__(
        self,
        settings: Any,
        *,
        daemon_id: str,
        account: str,
        port: int,
        write_interval: float = ASSET_LEASE_WRITE_INTERVAL,
        stale_after: float = ASSET_LEASE_STALE_SECONDS,
        frame_stale_after: float = ASSET_FRAME_STALE_SECONDS,
    ) -> None:
        self.settings = settings
        self.daemon_id = str(daemon_id)
        self.account = str(account)
        self.port = int(port)
        self.root = asset_lease_dir(settings)
        self.write_interval = float(write_interval)
        self.stale_after = float(stale_after)
        self.frame_stale_after = float(frame_stale_after)
        self._last_write: Dict[str, float] = {}
        self._owned: set[str] = set()

    def path_for(self, symbol: str) -> Path:
        safe = "".join(
            char if char.isalnum() or char in "-_." else "_"
            for char in str(symbol)
        )
        return self.root / f"{safe}.json"

    def _payload(self, symbol: str, active_id: int, now: float) -> Dict[str, Any]:
        return {
            "symbol": str(symbol),
            "active_id": int(active_id),
            "owner_id": self.daemon_id,
            "account": self.account,
            "port": self.port,
            "pid": os.getpid(),
            "updated_at": now,
            "last_frame_at": now,
        }

    def read(self, symbol: str) -> Optional[Dict[str, Any]]:
        return _read_json(self.path_for(symbol))

    def _create_exclusive(self, path: Path, payload: Mapping[str, Any]) -> bool:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        except OSError:
            return False
        try:
            os.write(fd, (json.dumps(dict(payload), sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return True

    def claim(self, symbol: str, *, active_id: int, now: Optional[float] = None) -> bool:
        moment = time.time() if now is None else float(now)
        path = self.path_for(symbol)
        if symbol in self._owned:
            last_write = self._last_write.get(symbol, 0.0)
            if moment - last_write >= self.write_interval:
                _atomic_write(path, self._payload(symbol, active_id, moment))
                self._last_write[symbol] = moment
            return True
        existing = self.read(symbol)
        if existing is not None:
            if str(existing.get("owner_id") or "") == self.daemon_id:
                self._owned.add(symbol)
                self._last_write[symbol] = moment
                _atomic_write(path, self._payload(symbol, active_id, moment))
                return True
            updated = existing.get("updated_at")
            last_frame = existing.get("last_frame_at", updated)
            updated_age = (
                moment - float(updated)
                if isinstance(updated, (int, float)) and not isinstance(updated, bool)
                else None
            )
            frame_age = (
                moment - float(last_frame)
                if isinstance(last_frame, (int, float))
                and not isinstance(last_frame, bool)
                else None
            )
            stale = (
                updated_age is None
                or updated_age > self.stale_after
                or frame_age is None
                or frame_age > self.frame_stale_after
            )
            if not stale:
                return False
            try:
                path.unlink()
            except OSError:
                pass
        if not self._create_exclusive(path, self._payload(symbol, active_id, moment)):
            return False
        self._owned.add(symbol)
        self._last_write[symbol] = moment
        return True

    def release(self, symbol: str) -> None:
        path = self.path_for(symbol)
        existing = self.read(symbol)
        if existing and str(existing.get("owner_id") or "") == self.daemon_id:
            try:
                path.unlink()
            except OSError:
                pass
        self._owned.discard(symbol)
        self._last_write.pop(symbol, None)

    def release_all(self) -> None:
        for symbol in list(self._owned):
            self.release(symbol)

    def is_leader(self, symbol: str) -> bool:
        return symbol in self._owned


class DaemonTickCollector:
    """Write every configured catalog asset's live ticks from the daemon stream."""

    def __init__(
        self,
        settings: Any,
        *,
        daemon_id: str,
        account: str = "",
        port: int = 0,
    ) -> None:
        self.settings = settings
        self.daemon_id = str(daemon_id)
        self.account = str(account)
        self.port = int(port)
        self.root = Path(settings.storage.tick_root)
        registry = AssetRegistry.load(default_registry_path(settings.repo_root))
        self.lanes_by_symbol: Dict[str, Any] = {}
        self.active_id_to_symbol: Dict[int, str] = {}
        for lane in getattr(settings, "lanes", []):
            symbol = str(lane.asset.symbol)
            active_id = lane.asset.active_id
            if active_id is None:
                entry = registry.find(symbol)
                if entry is not None:
                    active_id = entry.active_id
            try:
                aid = int(active_id) if active_id is not None else None
            except (TypeError, ValueError):
                aid = None
            self.lanes_by_symbol[symbol] = lane
            if aid is not None:
                self.active_id_to_symbol[aid] = symbol
        self.lease = AssetCollectionLease(
            settings,
            daemon_id=self.daemon_id,
            account=self.account,
            port=self.port,
        )
        self.stores: Dict[str, TickStore] = {}
        self.stats: Dict[str, Dict[str, Any]] = {}
        for symbol in self.lanes_by_symbol:
            aid = None
            for active_id, name in self.active_id_to_symbol.items():
                if name == symbol:
                    aid = active_id
                    break
            self.stats[symbol] = {
                "symbol": symbol,
                "active_id": aid,
                "ticks": 0,
                "accepted": 0,
                "written": 0,
                "skipped": 0,
                "duplicate": 0,
                "stale": 0,
                "malformed": 0,
                "not_leader": 0,
                "last_tick_at": None,
            }
        self._sequence = 0
        self._previous_price: Dict[str, float] = {}
        self._seen_frames: Dict[int, "OrderedDict[tuple, float]"] = {}
        self._last_flush = 0.0

    def _is_duplicate(
        self, active_id: int, key: tuple[Any, ...], now: float
    ) -> bool:
        window = (
            DEDUPE_AT_WINDOW_SECONDS
            if key[0] == "at"
            else DEDUPE_FALLBACK_WINDOW_SECONDS
        )
        seen = self._seen_frames.setdefault(active_id, OrderedDict())
        cutoff = now - max(DEDUPE_AT_WINDOW_SECONDS, DEDUPE_FALLBACK_WINDOW_SECONDS)
        while seen:
            _first, first_seen = next(iter(seen.items()))
            if first_seen < cutoff:
                seen.popitem(last=False)
            else:
                break
        previous = seen.get(key)
        if previous is not None and now - float(previous) <= window:
            seen[key] = now
            seen.move_to_end(key)
            return True
        seen[key] = now
        seen.move_to_end(key)
        return False

    def on_frame(self, data: Mapping[str, Any], received_at: float) -> None:
        if data.get("name") != "candle-generated":
            return
        message = data.get("msg")
        parsed = parse_candle_tick(data)
        if parsed is None:
            active_id = None
            symbol = ""
            if isinstance(message, Mapping):
                try:
                    active_id = int(message.get("active_id"))
                except (TypeError, ValueError):
                    active_id = None
                if active_id is not None:
                    symbol = self.active_id_to_symbol.get(active_id, "")
                    if symbol and symbol in self.stats:
                        self.stats[symbol]["malformed"] += 1
            return
        active_id, price, broker_at = parsed
        symbol = self.active_id_to_symbol.get(int(active_id))
        if not symbol:
            return
        stat = self.stats.setdefault(
            symbol,
            {
                "symbol": symbol,
                "active_id": int(active_id),
                "ticks": 0,
                "accepted": 0,
                "written": 0,
                "skipped": 0,
                "duplicate": 0,
                "stale": 0,
                "malformed": 0,
                "not_leader": 0,
                "last_tick_at": None,
            },
        )
        stat["ticks"] += 1
        if broker_at is not None and float(received_at) - float(broker_at) > STALE_AFTER_SECONDS:
            stat["stale"] += 1
            return
        key = TickFeed._frame_identity(int(active_id), message)
        if self._is_duplicate(int(active_id), key, float(received_at)):
            stat["duplicate"] += 1
            return
        if not self.lease.claim(
            symbol, active_id=int(active_id), now=float(received_at)
        ):
            stat["not_leader"] += 1
            return
        store = self.stores.get(symbol)
        if store is None:
            store = TickStore(self.root, symbol)
            self.stores[symbol] = store
        self._sequence += 1
        previous = self._previous_price.get(symbol, 0.0)
        tick = TickData(
            current_price=float(price),
            previous_price=float(previous),
            timestamp_ms=int(float(received_at) * 1000.0),
            asset=symbol,
            bid=float(price),
            ask=float(price),
            sequence=self._sequence,
        )
        self._previous_price[symbol] = float(price)
        written = store.record(tick)
        if written:
            stat["written"] += 1
            handle = getattr(store, "_handle", None)
            if handle is not None:
                try:
                    handle.flush()
                except OSError:
                    pass
        else:
            stat["skipped"] += 1
        stat["accepted"] += 1
        stat["last_tick_at"] = float(received_at)

    def flush(self, *, now: Optional[float] = None) -> None:
        moment = time.time() if now is None else float(now)
        if moment - self._last_flush < 1.0:
            return
        self._last_flush = moment
        for store in list(self.stores.values()):
            try:
                store.flush()
            except OSError as exc:
                LOGGER.warning("daemon tick flush failed: %s", exc)

    def close(self) -> None:
        for store in list(self.stores.values()):
            try:
                store.close()
            except Exception:
                LOGGER.exception("daemon tick store close failed")
        self.stores.clear()
        self.lease.release_all()

    def status(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        moment = time.time() if now is None else float(now)
        rows: List[Dict[str, Any]] = []
        total_written = 0
        total_ticks = 0
        for symbol in sorted(self.stats):
            stat = self.stats[symbol]
            lease = self.lease.read(symbol)
            leader = bool(
                lease and str(lease.get("owner_id") or "") == self.daemon_id
            ) or self.lease.is_leader(symbol)
            lane = self.lanes_by_symbol.get(symbol)
            schedule = getattr(getattr(lane, "asset", None), "schedule", None)
            try:
                market_open = bool(schedule.is_open(moment)) if schedule is not None else True
            except Exception:
                market_open = True
            last = stat.get("last_tick_at")
            age = round(max(0.0, moment - float(last)), 1) if last is not None else None
            if not market_open:
                state = "market_closed"
            elif leader and age is not None and age <= 15.0:
                state = "collecting"
            elif leader:
                state = "waiting"
            elif lease is not None:
                state = "standby"
            else:
                state = "waiting"
            row = {
                "symbol": symbol,
                "active_id": stat.get("active_id"),
                "status": state,
                "leader": leader,
                "owner": (
                    {
                        "owner_id": lease.get("owner_id"),
                        "account": lease.get("account"),
                        "port": lease.get("port"),
                    }
                    if lease
                    else None
                ),
                "market_open": market_open,
                "ticks": int(stat.get("ticks", 0)),
                "accepted": int(stat.get("accepted", 0)),
                "written": int(stat.get("written", 0)),
                "skipped": int(stat.get("skipped", 0)),
                "duplicate": int(stat.get("duplicate", 0)),
                "stale": int(stat.get("stale", 0)),
                "not_leader": int(stat.get("not_leader", 0)),
                "last_tick_at": last,
                "last_tick_age_seconds": age,
                "provenance": "live",
            }
            rows.append(row)
            total_written += int(stat.get("written", 0))
            total_ticks += int(stat.get("ticks", 0))
        return {
            "daemon_id": self.daemon_id,
            "account": self.account,
            "port": self.port,
            "leader": any(row["leader"] for row in rows),
            "assets": rows,
            "collectors": rows,
            "written": total_written,
            "ticks": total_ticks,
            "updated_at": moment,
        }


# ---------------------------------------------------------------------------
# daemon service
# ---------------------------------------------------------------------------


def _settings_fingerprint(settings: Any) -> str:
    method = getattr(settings, "settings_hash", None)
    if not callable(method):
        return ""
    try:
        return str(method())
    except Exception:
        return ""


def _account_settings_fingerprint(settings: Any) -> str:
    method = getattr(settings, "account_settings_hash", None)
    if not callable(method):
        return ""
    try:
        return str(method())
    except Exception:
        return ""


class BridgeDaemonService:
    """Owns the daemon socket, coordinator, collector, and lifecycle registry."""

    def __init__(
        self,
        settings: Settings,
        *,
        host: Optional[str] = None,
        port: Optional[int] = None,
        account: Optional[str] = None,
        daemon_id: Optional[str] = None,
    ) -> None:
        self.settings = settings
        self._settings_hash = _settings_fingerprint(settings)
        self._account_settings_hash = _account_settings_fingerprint(settings)
        self.account = str(account or getattr(settings, "account_name", "") or "")
        self.host = str(host or settings.bridge.host)
        self.port = int(port or settings.bridge.port)
        self.pid = os.getpid()
        self.daemon_id = str(
            daemon_id or f"daemon-{self.port}-{self.pid}"
        )
        self.daemon = BridgeDaemon(host=self.host, port=self.port)
        self.daemon.account = self.account
        self.daemon.pid = self.pid
        self.coordinator = AccountCoordinator(settings)
        self.coordinator.ingest_legacy_state()
        self.collector = DaemonTickCollector(
            settings,
            daemon_id=self.daemon_id,
            account=self.account,
            port=self.port,
        )
        self.cached_snapshot: Dict[str, Any] = {}
        self._coordinator_task: Optional[asyncio.Task] = None
        self.daemon.tick_handler = self.collector.on_frame
        self.daemon.coordinator_handler = self._coordinator_request
        self.daemon.control_handler = self._on_extension_control
        self.daemon.daemon_status_provider = self._daemon_document
        self.coordinator.on_change = self._schedule_coordinator_update
        self._started_at = time.time()
        self._registry_path = daemon_registry_path(settings, self.port)
        self._stop_marker = daemon_stop_path(settings, self.port)

    async def _configure_from_runner(
        self,
        fields: Mapping[str, Any],
        runner: Mapping[str, Any],
    ) -> Dict[str, Any]:
        raw_path = str(fields.get("settings_path") or "").strip()
        expected_hash = str(fields.get("settings_hash") or "").strip()
        expected_account_hash = str(
            fields.get("account_settings_hash") or ""
        ).strip()
        if not raw_path:
            return {"ok": False, "error": "settings_path_required"}
        repo_root = Path(getattr(self.settings, "repo_root", ".") or ".")
        path = Path(raw_path)
        if not path.is_absolute():
            path = repo_root / path
        try:
            path = path.resolve()
        except OSError:
            pass
        if expected_account_hash:
            unchanged = bool(
                self._account_settings_hash
                and expected_account_hash == self._account_settings_hash
            )
        else:
            unchanged = bool(
                expected_hash
                and self._settings_hash
                and expected_hash == self._settings_hash
            )
        if unchanged:
            return {
                "ok": True,
                "reconfigured": False,
                "settings_hash": self._settings_hash,
                "account_settings_hash": self._account_settings_hash,
                "settings_path": str(getattr(self.settings, "source_path", path)),
                "snapshot": await self.coordinator.snapshot(),
            }
        try:
            new_settings = load_settings(
                path,
                account=self.account or None,
                repo_root=repo_root,
            )
        except (SettingsError, OSError, ValueError) as exc:
            return {"ok": False, "error": f"settings_reload_failed: {exc}"}
        new_hash = _settings_fingerprint(new_settings)
        new_account_hash = _account_settings_fingerprint(new_settings)
        if expected_account_hash:
            hash_matches = bool(
                new_account_hash and new_account_hash == expected_account_hash
            )
        else:
            hash_matches = not expected_hash or new_hash == expected_hash
        if not hash_matches:
            return {
                "ok": False,
                "error": (
                    "settings_hash_mismatch: settings changed during reload; "
                    "restart the runner"
                ),
            }
        if (
            expected_account_hash
            and new_account_hash
            and new_account_hash == self._account_settings_hash
        ):
            return {
                "ok": True,
                "reconfigured": False,
                "settings_hash": self._settings_hash,
                "account_settings_hash": self._account_settings_hash,
                "settings_path": str(
                    getattr(self.settings, "source_path", path)
                ),
                "snapshot": await self.coordinator.snapshot(),
            }
        current = self.settings
        if (
            int(new_settings.bridge.port) != int(self.port)
            or str(new_settings.account_name or "") != str(self.account or "")
        ):
            return {
                "ok": False,
                "error": "settings_account_port_mismatch: restart the bridge daemon",
            }
        if (
            str(new_settings.mode or "") != str(current.mode or "")
            or str(new_settings.account_kind or "")
            != str(current.account_kind or "")
            or getattr(new_settings.execution, "demo_balance_id", None)
            != getattr(current.execution, "demo_balance_id", None)
            or getattr(new_settings.execution, "live_balance_id", None)
            != getattr(current.execution, "live_balance_id", None)
        ):
            return {
                "ok": False,
                "error": "settings_account_identity_mismatch: restart the bridge daemon",
            }
        result = await self.coordinator.reconfigure(new_settings)
        if not result.get("ok"):
            return result
        self.settings = new_settings
        self._settings_hash = new_hash
        self._account_settings_hash = new_account_hash
        if hasattr(self.collector, "settings"):
            self.collector.settings = new_settings
        LOGGER.info(
            "coordinator reconfigured from %s (account_hash=%s hash=%s "
            "stake_mode=%s martingale=%s)",
            path,
            new_account_hash[:12],
            new_hash[:12],
            result.get("stake_mode"),
            result.get("martingale_enabled"),
        )
        return {
            **result,
            "settings_path": str(path),
            "settings_hash": new_hash,
            "account_settings_hash": new_account_hash,
        }

    async def _coordinator_request(
        self,
        op: str,
        fields: Mapping[str, Any],
        runner: Mapping[str, Any],
    ) -> Dict[str, Any]:
        action = str(op or "").strip().lower()
        if action in ("configure", "configure_settings", "sync_settings"):
            return await self._configure_from_runner(fields, runner)
        if action in ("start_run", "reset_run_state", "run_started"):
            data = dict(fields or {})
            caller = str(
                data.get("run_id") or (runner or {}).get("run_id") or ""
            )
            data["run_id"] = caller
            others = sorted(
                {
                    str(state.get("run_id") or "")
                    for state in self.daemon.runners.values()
                    if state is not runner
                    and str(state.get("run_id") or "")
                    and str(state.get("run_id") or "") != caller
                }
            )
            data["other_active_runs"] = others
            result = await self.coordinator.handle(action, data, runner)
            self._schedule_coordinator_update()
            return result
        result = await self.coordinator.handle(op, fields, runner)
        if action not in ("state", "status", "snapshot"):
            self._schedule_coordinator_update()
        return result

    def _schedule_coordinator_update(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._coordinator_task is not None and not self._coordinator_task.done():
            return
        self._coordinator_task = loop.create_task(self._publish_coordinator_state())

    async def _publish_coordinator_state(self) -> None:
        try:
            snapshot = await self.coordinator.snapshot()
            self.cached_snapshot = snapshot
            await self.daemon.broadcast_runner_event(
                {"action": "coordinator_state", "state": snapshot}
            )
            await self.daemon.publish_daemon_heartbeat()
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("coordinator state broadcast failed")

    async def _on_extension_control(self, action: str) -> None:
        normalized = str(action or "").strip().lower()
        if normalized in ("stop", "stop_runner", "shutdown"):
            try:
                request_stop(self.settings, self.account or None)
            except Exception:
                LOGGER.exception("writing account stop marker failed")

    def _daemon_document(self) -> Dict[str, Any]:
        return {
            "daemon_id": self.daemon_id,
            "account": self.account,
            "host": self.host,
            "port": self.port,
            "pid": self.pid,
            "started_at": self._started_at,
            "collection": self.collector.status(),
            "coordinator": dict(self.cached_snapshot or {}),
        }

    def _registry_payload(self, status: str = "running") -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "daemon_id": self.daemon_id,
            "account": self.account,
            "host": self.host,
            "port": self.port,
            "pid": self.pid,
            "status": status,
            "started_at": self._started_at,
            "updated_at": time.time(),
            "settings_path": str(getattr(self.settings, "source_path", "")),
            "repo_root": str(getattr(self.settings, "repo_root", "")),
            "runner_runs": [
                {
                    "run_id": rid,
                    "status": status_doc.get("status"),
                    "lane_set": status_doc.get("lane_set_name")
                    or status_doc.get("lane_set"),
                    "excluded_lanes": list(status_doc.get("excluded_lanes") or []),
                    "lanes": status_doc.get("lanes_selected")
                    or [
                        lane.get("symbol")
                        for lane in (status_doc.get("lanes") or [])
                        if isinstance(lane, Mapping)
                    ],
                }
                for rid, status_doc in sorted(self.daemon.runner_statuses.items())
            ],
            "runner_count": len(self.daemon.runner_statuses),
            "collection": self._daemon_document()["collection"],
            "coordinator": dict(self.cached_snapshot or {}),
        }

    async def _write_registry(self) -> None:
        _atomic_write(self._registry_path, self._registry_payload())

    async def _background(self, stop_event: asyncio.Event) -> None:
        last_flush = 0.0
        last_registry = 0.0
        while not stop_event.is_set():
            try:
                now = time.time()
                if self._stop_marker.exists():
                    stop_event.set()
                    break
                self.collector.flush(now=now)
                if now - last_flush >= 1.0:
                    last_flush = now
                    snapshot = await self.coordinator.snapshot()
                    self.cached_snapshot = snapshot
                    await self.daemon.publish_daemon_heartbeat()
                if now - last_registry >= 1.0:
                    last_registry = now
                    await self._write_registry()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.exception("daemon background heartbeat failed; continuing")
            await asyncio.sleep(0.2)

    async def run(self, *, stop_event: Optional[asyncio.Event] = None) -> None:
        event = stop_event or asyncio.Event()
        self.daemon.stop_event = event
        self.cached_snapshot = await self.coordinator.snapshot()
        self._registry_path.parent.mkdir(parents=True, exist_ok=True)
        await self._write_registry()
        serve_task = asyncio.create_task(self.daemon.serve(stop=event))
        background_task = asyncio.create_task(self._background(event))
        try:
            await serve_task
        finally:
            event.set()
            if not background_task.done():
                background_task.cancel()
            try:
                await background_task
            except (asyncio.CancelledError, Exception):
                pass
            if self._coordinator_task is not None and not self._coordinator_task.done():
                self._coordinator_task.cancel()
                try:
                    await self._coordinator_task
                except (asyncio.CancelledError, Exception):
                    pass
            self.collector.close()
            try:
                await self.coordinator.reset_ladder("daemon_shutdown")
            except Exception:
                LOGGER.exception("daemon shutdown martingale reset failed")
            for path in (self._registry_path, self._stop_marker):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass

    async def _write_registry_stopped(self) -> None:
        try:
            _atomic_write(self._registry_path, self._registry_payload("stopped"))
        except OSError:
            pass


def load_daemon_settings(
    settings_path: Path | str,
    *,
    repo_root: Path | str | None = None,
    account: Optional[str] = None,
) -> Settings:
    return load_settings(
        settings_path,
        account=account,
        repo_root=repo_root,
    )


__all__ = [
    "AssetCollectionLease",
    "BridgeDaemonService",
    "DaemonTickCollector",
    "daemon_dir",
    "daemon_log_path",
    "daemon_registry_path",
    "daemon_stop_path",
    "ensure_daemon",
    "list_daemons",
    "load_daemon_settings",
    "port_listening",
    "stop_daemons",
]
