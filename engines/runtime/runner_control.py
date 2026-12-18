"""Runner lifecycle helpers: active registry and graceful stop markers.

The registry is one small JSON file per bridge port under ``data/runs/active``
so two runners on different accounts/ports never race on a shared file. The
operator tools and the Chrome extension status can inspect it without binding
the account's bridge port.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

#: A registry entry older than this is shown as stale by the status tool.
ACTIVE_STALE_SECONDS = 30.0
COLLECTOR_LEASE_STALE_SECONDS = 20.0

GLOBAL_STOP_NAME = "STOP"
ACCOUNT_STOP_SUFFIX = ".stop"


def active_dir(settings: Any) -> Path:
    root = Path(getattr(getattr(settings, "storage", None), "data_root", "") or "data")
    return root / "trade" / "active-runners"


def active_port_dir(settings: Any, port: int) -> Path:
    return active_dir(settings) / str(int(port))


def active_path(settings: Any, port: int, run_id: Optional[str] = None) -> Path:
    """One registry file per run; legacy flat ``<port>.json`` is read-only."""
    if run_id:
        safe = "".join(
            char if char.isalnum() or char in "-_." else "_"
            for char in str(run_id)
        )
        return active_port_dir(settings, port) / f"{safe}.json"
    return active_dir(settings) / f"{int(port)}.json"


def _atomic_write(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
    )
    tmp.write_text(
        json.dumps(dict(payload), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _has_storage(settings: Any) -> bool:
    return (
        getattr(getattr(settings, "storage", None), "run_root", None) is not None
        and getattr(getattr(settings, "storage", None), "data_root", None) is not None
    )


def register_active_runner(
    settings: Any,
    *,
    run_id: str,
    account: str,
    port: int,
    pid: Optional[int] = None,
    mode: str = "",
    account_kind: str = "",
    signal_set: str = "",
    signal_mode: str = "",
    stake_mode: str = "",
    status: str = "starting",
    started_at: Optional[float] = None,
    lane_set: Optional[str] = None,
    lane_set_path: Optional[Any] = None,
    lane_set_sha256: Optional[str] = None,
    lane_selection_source: str = "catalog",
    excluded_lanes: Optional[list[str]] = None,
    lanes: Optional[list[str]] = None,
    trading_lanes: Optional[list[str]] = None,
    collect_only_lanes: Optional[list[str]] = None,
    configured_max_open_trades: Optional[int] = None,
) -> Path:
    if not _has_storage(settings):
        return active_path(settings, port)
    now = time.time()
    payload = {
        "run_id": str(run_id),
        "account": str(account),
        "port": int(port),
        "pid": int(pid if pid is not None else os.getpid()),
        "mode": str(mode),
        "account_kind": str(account_kind),
        "signal_set": str(signal_set),
        "signal_mode": str(signal_mode),
        "stake_mode": str(stake_mode),
        "status": str(status),
        "started_at": float(started_at if started_at is not None else now),
        "updated_at": now,
        "lane_set": str(lane_set) if lane_set else None,
        "lane_set_path": str(lane_set_path) if lane_set_path else None,
        "lane_set_sha256": lane_set_sha256,
        "lane_selection_source": str(lane_selection_source or "catalog"),
        "excluded_lanes": [str(item) for item in (excluded_lanes or [])],
        "lanes": [str(item) for item in (lanes or [])],
        "trading_lanes": [str(item) for item in (trading_lanes or [])],
        "collect_only_lanes": [str(item) for item in (collect_only_lanes or [])],
        "configured_max_open_trades": (
            int(configured_max_open_trades)
            if configured_max_open_trades is not None
            else None
        ),
    }
    path = active_path(settings, port, run_id)
    _atomic_write(path, payload)
    return path


def _find_registry_path(settings: Any, port: int, run_id: str) -> Optional[Path]:
    candidate = active_path(settings, port, run_id)
    if candidate.is_file():
        return candidate
    legacy = active_path(settings, port)
    if legacy.is_file():
        try:
            payload = json.loads(legacy.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        if str(payload.get("run_id") or "") == str(run_id):
            return legacy
    port_dir = active_port_dir(settings, port)
    if port_dir.is_dir():
        for path in port_dir.glob("*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if str(payload.get("run_id") or "") == str(run_id):
                return path
    return None


def update_active_runner(settings: Any, *, port: int, run_id: str, **fields: Any) -> None:
    if not _has_storage(settings):
        return
    path = _find_registry_path(settings, port, run_id)
    if path is None:
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {}
    if str(payload.get("run_id") or "") != str(run_id):
        return
    payload.update({key: value for key, value in fields.items() if value is not None})
    payload["updated_at"] = time.time()
    target = active_path(settings, port, run_id)
    _atomic_write(target, payload)
    if path != target:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def unregister_active_runner(settings: Any, *, port: int, run_id: Optional[str] = None) -> None:
    if not _has_storage(settings):
        return
    paths: list[Path] = []
    if run_id is not None:
        found = _find_registry_path(settings, port, run_id)
        if found is not None:
            paths.append(found)
    else:
        legacy = active_path(settings, port)
        if legacy.is_file():
            paths.append(legacy)
        port_dir = active_port_dir(settings, port)
        if port_dir.is_dir():
            paths.extend(port_dir.glob("*.json"))
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    port_dir = active_port_dir(settings, port)
    if port_dir.is_dir():
        try:
            port_dir.rmdir()
        except OSError:
            pass


def list_active_runners(
    settings: Any,
    *,
    now: Optional[float] = None,
    stale_after: float = ACTIVE_STALE_SECONDS,
) -> List[Dict[str, Any]]:
    if not _has_storage(settings):
        return []
    moment = time.time() if now is None else float(now)
    root = active_dir(settings)
    if not root.is_dir():
        return []
    found: List[Dict[str, Any]] = []
    candidates = sorted(root.glob("*.json"))
    candidates.extend(sorted(root.glob("*/*.json")))
    for path in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        updated = payload.get("updated_at")
        age = None
        if isinstance(updated, (int, float)) and not isinstance(updated, bool):
            age = round(max(0.0, moment - float(updated)), 1)
        payload["registry_path"] = str(path)
        payload["age_seconds"] = age
        payload["stale"] = bool(age is None or age > float(stale_after))
        found.append(payload)
    found.sort(
        key=lambda row: (
            int(row.get("port") or 0),
            str(row.get("account") or ""),
            str(row.get("run_id") or ""),
        )
    )
    return found


def stop_paths(settings: Any, account: str) -> tuple[Path, Path]:
    trade_root = Path(getattr(getattr(settings, "storage", None), "data_root", "") or "data") / "trade"
    return trade_root / GLOBAL_STOP_NAME, trade_root / f"{account}{ACCOUNT_STOP_SUFFIX}"


def request_stop(settings: Any, account: Optional[str] = None) -> Path:
    global_path, account_path = stop_paths(settings, str(account or ""))
    path = global_path if account is None else account_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"requested_at={time.time():.3f}\n"
        + (f"account={account}\n" if account else "scope=global\n"),
        encoding="utf-8",
    )
    return path


def pending_stop_reason(settings: Any, account: str) -> Optional[str]:
    global_path, account_path = stop_paths(settings, account)
    if global_path.exists():
        return "stop_file"
    if account_path.exists():
        return f"stop_file:{account}"
    return None


def clear_account_stop(settings: Any, account: str) -> None:
    _global, account_path = stop_paths(settings, account)
    try:
        account_path.unlink()
    except FileNotFoundError:
        pass



def collector_lock_path(settings: Any) -> Path:
    root = Path(getattr(getattr(settings, "storage", None), "data_root", "") or "data")
    return root / "trade" / "collector.lock"


class CollectionLease:
    """Single-writer lease for the shared live tick corpus.

    Every running account can carry the collection lanes, but only the lease
    holder appends to ``data/ticks``. If the holder exits or stalls past
    ``stale_after`` seconds, another active runner takes over on a heartbeat.
    """

    def __init__(
        self,
        settings: Any,
        *,
        run_id: str,
        port: int,
        account: str,
        pid: Optional[int] = None,
        stale_after: float = COLLECTOR_LEASE_STALE_SECONDS,
    ) -> None:
        self.settings = settings
        self.run_id = str(run_id)
        self.port = int(port)
        self.account = str(account)
        self.pid = int(pid if pid is not None else os.getpid())
        self.stale_after = float(stale_after)
        self.is_leader = False
        self.owner: Dict[str, Any] = {}
        self._enabled = _has_storage(settings)

    def _payload(self, now: float) -> Dict[str, Any]:
        return {
            "run_id": self.run_id,
            "port": self.port,
            "account": self.account,
            "pid": self.pid,
            "updated_at": now,
        }

    def _read_owner(self, path: Path) -> Optional[Dict[str, Any]]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def renew(self, now: Optional[float] = None) -> bool:
        if not self._enabled:
            self.is_leader = False
            return False
        moment = time.time() if now is None else float(now)
        path = collector_lock_path(self.settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = self._payload(moment)
        existing = self._read_owner(path)
        if existing is not None and str(existing.get("run_id") or "") == self.run_id:
            try:
                path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
            except OSError:
                self.is_leader = False
                return False
            self.owner = payload
            self.is_leader = True
            return True
        if existing is not None:
            updated = existing.get("updated_at")
            age = (
                moment - float(updated)
                if isinstance(updated, (int, float)) and not isinstance(updated, bool)
                else None
            )
            if age is None or age > self.stale_after:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    self.owner = dict(existing)
                    self.is_leader = False
                    return False
            else:
                self.owner = dict(existing)
                self.is_leader = False
                return False
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            self.owner = self._read_owner(path) or {}
            self.is_leader = False
            return False
        except OSError:
            self.is_leader = False
            return False
        try:
            os.write(fd, (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        self.owner = payload
        self.is_leader = True
        return True

    def release(self) -> None:
        if not self._enabled:
            self.is_leader = False
            return
        path = collector_lock_path(self.settings)
        existing = self._read_owner(path)
        if existing is not None and str(existing.get("run_id") or "") == self.run_id:
            try:
                path.unlink()
            except OSError:
                pass
        self.is_leader = False
        self.owner = {}

    def snapshot(self) -> Dict[str, Any]:
        return {
            "leader": bool(self.is_leader),
            "run_id": self.run_id,
            "port": self.port,
            "account": self.account,
            "pid": self.pid,
            "owner": dict(self.owner),
            "stale_after_seconds": self.stale_after,
        }
