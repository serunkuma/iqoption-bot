"""Reconstruct one recorded trade or candidate from asset + local time.

The reconstruction is intentionally read-only and offline: it reads the run
journals, candidate ledger, tick store, and model artifacts that already exist
on disk. It never connects to the bridge or sends anything to the broker.

The public entry point is :func:`reconstruct`; the CLI under
``tools/eval_trade`` is a thin wrapper around it.
"""

from __future__ import annotations

import csv
import json
import math
import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.storage.lane_layout import lane_files, read_files

from engines.risk.bust import wilson_interval
from engines.signal.event_driven.context_card import render_context_card_markdown
from engines.signal.event_driven.feature_schema import FEATURE_NAMES
from engines.signal.event_driven.reentry import (
    chain_names,
    check_candidate,
    requirements_at,
)

SCHEMA_VERSION = 1
DEFAULT_WINDOW_SECONDS = 60.0
DEFAULT_TICK_WALK_SECONDS = 180
DEFAULT_CONTEXT_MINUTES = 15
DEFAULT_POST_SECONDS = 300
EVENT_NAMES = {
    1: "edge_probe",
    2: "edge_reentry",
    3: "centre_touch",
    4: "extreme_sweep",
    5: "macro_extreme_test",
}
HOUR_BUCKETS = (
    ("asia", 0, 7),
    ("london", 7, 12),
    ("overlap", 12, 16),
    ("us", 16, 21),
    ("late", 21, 24),
)


class ReconstructionError(ValueError):
    """Raised when a requested trade or candidate cannot be resolved."""


@dataclass(frozen=True)
class ResearchEnvironment:
    repo_root: Path
    data_root: Path
    run_root: Path
    ledger_root: Path
    tick_root: Path
    datasets_root: Path
    symbol_hint: Optional[str] = None
    offset_minutes_hint: Optional[int] = None
    active_id_hint: Optional[Any] = None
    decision_root: Optional[Path] = None


def canonical_asset(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()


def _safe_asset(asset: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(asset)).strip().rstrip(".")
    return cleaned or "asset"


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _round(value: Any, digits: int = 6) -> Optional[float]:
    number = _finite(value)
    return None if number is None else round(number, digits)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _read_jsonl(path: Path) -> List[dict[str, Any]]:
    rows: List[dict[str, Any]] = []
    if not path.is_file():
        return rows
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return []
    return rows


def _zone(offset_minutes: int) -> timezone:
    return timezone(timedelta(minutes=int(offset_minutes)))


def zone_label(offset_minutes: int) -> str:
    sign = "+" if offset_minutes >= 0 else "-"
    hours, minutes = divmod(abs(int(offset_minutes)), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def format_local(epoch: Optional[float], offset_minutes: int, *, ms: bool = True) -> Optional[str]:
    number = _finite(epoch)
    if number is None:
        return None
    value = datetime.fromtimestamp(number, tz=_zone(offset_minutes))
    if ms:
        return value.strftime("%Y-%m-%d %H:%M:%S.") + f"{value.microsecond // 1000:03d}"
    return value.strftime("%Y-%m-%d %H:%M:%S")


def format_utc(epoch: Optional[float], *, ms: bool = True) -> Optional[str]:
    number = _finite(epoch)
    if number is None:
        return None
    value = datetime.fromtimestamp(number, tz=timezone.utc)
    if ms:
        return value.strftime("%Y-%m-%d %H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"
    return value.strftime("%Y-%m-%d %H:%M:%SZ")


_TIME_ONLY = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}(?:\.\d+)?))?$")


def parse_requested_time(
    text: str,
    offset_minutes: int,
    *,
    anchor_date: Optional[str] = None,
) -> Tuple[float, Optional[Tuple[int, int, float]]]:
    """Parse a time string into an epoch.

    Naive values are interpreted in ``offset_minutes``. Time-only text returns
    ``(0.0, (hour, minute, seconds))`` so the caller can resolve the latest
    matching date first.
    """

    raw = str(text or "").strip()
    if not raw:
        raise ReconstructionError("--time is required")
    match = _TIME_ONLY.match(raw)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2))
        seconds = float(match.group(3) or 0.0)
        if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= seconds < 60):
            raise ReconstructionError(f"time out of range: {text!r}")
        if anchor_date is None:
            return 0.0, (hour, minute, seconds)
        day = date.fromisoformat(anchor_date)
        value = datetime(
            day.year,
            day.month,
            day.day,
            hour,
            minute,
            int(seconds),
            int((seconds - int(seconds)) * 1_000_000),
            tzinfo=_zone(offset_minutes),
        )
        return value.timestamp(), None
    cleaned = raw.replace("Z", "+00:00")
    try:
        value = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ReconstructionError(
            f"could not parse time {text!r}; use YYYY-MM-DD HH:MM[:SS] or HH:MM"
        ) from exc
    if value.tzinfo is None:
        value = value.replace(tzinfo=_zone(offset_minutes))
    if value.year == 1900 and anchor_date is not None:
        day = date.fromisoformat(anchor_date)
        value = value.replace(year=day.year, month=day.month, day=day.day)
    return value.timestamp(), None


def _time_of_day(epoch: float, offset_minutes: int) -> float:
    local = datetime.fromtimestamp(epoch, tz=_zone(offset_minutes))
    return local.hour * 3600 + local.minute * 60 + local.second + local.microsecond / 1e6


def _local_date(epoch: float, offset_minutes: int) -> str:
    return datetime.fromtimestamp(epoch, tz=_zone(offset_minutes)).strftime("%Y-%m-%d")


def _run_mode(run_dir: Path, meta: Mapping[str, Any]) -> str:
    mode = str(meta.get("mode") or "").strip().lower()
    if mode:
        return mode
    name = run_dir.name.lower()
    for candidate in ("live", "demo", "paper"):
        if f"-{candidate}-" in name or name.endswith(f"-{candidate}"):
            return candidate
    return ""


def _run_asset_entries(meta: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    entries: List[Mapping[str, Any]] = []
    asset = meta.get("asset")
    if isinstance(asset, Mapping):
        entries.append(asset)
    lanes = meta.get("lanes")
    if isinstance(lanes, list):
        for lane in lanes:
            if isinstance(lane, Mapping) and isinstance(lane.get("asset"), Mapping):
                entries.append(lane["asset"])
    settings_asset = (meta.get("settings") or {}).get("asset") if isinstance(meta.get("settings"), Mapping) else None
    if isinstance(settings_asset, Mapping):
        entries.append(settings_asset)
    return entries


def _run_matches_asset(run: Mapping[str, Any], asset_input: str, symbol_hint: Optional[str]) -> bool:
    token = canonical_asset(asset_input)
    hint = canonical_asset(symbol_hint) if symbol_hint else ""
    meta = run.get("meta") or {}
    for entry in _run_asset_entries(meta):
        symbol = canonical_asset(entry.get("symbol"))
        if symbol and (symbol == token or (hint and symbol == hint)):
            return True
        active_id = entry.get("active_id")
        if active_id is not None and str(active_id) == str(asset_input).strip():
            return True
    run_token = canonical_asset(run.get("symbol"))
    if run_token and (run_token == token or (hint and run_token == hint)):
        return True
    if run.get("active_id") is not None and str(run["active_id"]) == str(asset_input).strip():
        return True
    return False


def _offset_from_meta(meta: Mapping[str, Any]) -> Optional[int]:
    candidates: List[Mapping[str, Any]] = []
    settings = meta.get("settings")
    if isinstance(settings, Mapping):
        asset = settings.get("asset")
        if isinstance(asset, Mapping) and isinstance(asset.get("schedule"), Mapping):
            candidates.append(asset["schedule"])
        if isinstance(settings.get("lanes"), list):
            for lane in settings["lanes"]:
                if isinstance(lane, Mapping):
                    asset = lane.get("asset")
                    if isinstance(asset, Mapping) and isinstance(asset.get("schedule"), Mapping):
                        candidates.append(asset["schedule"])
    for entry in _run_asset_entries(meta):
        schedule = entry.get("schedule")
        if isinstance(schedule, Mapping):
            candidates.append(schedule)
    for schedule in candidates:
        raw = schedule.get("offset_minutes")
        if raw is not None:
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass
        raw = schedule.get("timezone_offset_hours")
        if raw is not None:
            try:
                return int(round(float(raw) * 60))
            except (TypeError, ValueError):
                pass
    return None


def discover_runs(
    env: ResearchEnvironment,
    asset_input: str,
    *,
    mode: Optional[str] = None,
    run_id: Optional[str] = None,
) -> List[dict[str, Any]]:
    found: List[dict[str, Any]] = []
    root = Path(env.run_root)
    if not root.is_dir():
        return found
    for path in sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
        if run_id and path.name != run_id:
            continue
        meta = _read_json(path / "run.json")
        run_mode = _run_mode(path, meta)
        if mode and run_mode != mode:
            continue
        asset_meta = meta.get("asset") if isinstance(meta.get("asset"), Mapping) else {}
        run = {
            "run_id": str(meta.get("run_id") or path.name),
            "dir": path,
            "mode": run_mode,
            "symbol": asset_meta.get("symbol") or meta.get("symbol"),
            "active_id": asset_meta.get("active_id"),
            "meta": meta,
            "started_at": meta.get("started_at"),
            "offset_minutes": _offset_from_meta(meta),
        }
        if _run_matches_asset(run, asset_input, env.symbol_hint):
            found.append(run)
    return found


def _merge_trades(run: Mapping[str, Any]) -> List[dict[str, Any]]:
    rows = _read_jsonl(Path(run["dir"]) / "trades.jsonl")
    trades: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    for row in rows:
        trade_id = str(row.get("trade_id") or "")
        if not trade_id:
            continue
        current = trades.setdefault(trade_id, {"trade_id": trade_id})
        if row.get("event") == "open":
            current["_open_row"] = row
        if row.get("event") == "settlement":
            current["_settlement_row"] = row
        for key, value in row.items():
            if key not in ("raw", "_open_row", "_settlement_row"):
                if value is not None or key not in current:
                    current[key] = value
        if "raw" in row:
            if row.get("event") == "settlement":
                current["settlement_raw"] = row.get("raw")
            else:
                current["open_raw"] = row.get("raw")
        current["_run"] = dict(run)
        current["run_id"] = run["run_id"]
    return list(trades.values())


def _trade_timestamps(trade: Mapping[str, Any]) -> List[float]:
    values: List[float] = []
    for key in ("entry_time", "expiry_time"):
        value = _finite(trade.get(key))
        if value is not None:
            values.append(value)
    context = trade.get("signal_context")
    if isinstance(context, Mapping):
        value = _finite(context.get("signal_timestamp"))
        if value is not None:
            values.append(value)
    return values


def _ledger_path(env: ResearchEnvironment, run: Mapping[str, Any]) -> Path:
    return Path(env.ledger_root) / str(run.get("mode") or "") / str(run.get("run_id") or "")


def _files_for_asset(
    directory: Path,
    filename: str,
    asset: Optional[str],
) -> List[Path]:
    """Pick canonical root file or the matching staged lane file."""
    canonical = directory / filename
    if canonical.is_file():
        return [canonical]
    staged = lane_files(directory, filename)
    if not asset:
        return [path for _lane, path in staged]
    token = canonical_asset(asset)
    matches = [
        path
        for lane, path in staged
        if canonical_asset(lane) == token or lane == str(asset)
    ]
    return matches


def _row_matches_asset(row: Mapping[str, Any], asset: Optional[str]) -> bool:
    if not asset:
        return True
    row_asset = row.get("asset")
    if row_asset is None:
        return True
    return canonical_asset(row_asset) == canonical_asset(asset)


def _load_ledger(
    env: ResearchEnvironment,
    run: Mapping[str, Any],
    asset: Optional[str] = None,
) -> Tuple[List[dict[str, Any]], Dict[str, Dict[int, dict[str, Any]]]]:
    directory = _ledger_path(env, run)
    candidates: List[dict[str, Any]] = []
    for path in _files_for_asset(directory, "candidates.jsonl", asset):
        for row in _read_jsonl(path):
            if _row_matches_asset(row, asset):
                candidates.append(row)
    wanted_ids = {
        str(row.get("candidate_id")) for row in candidates if row.get("candidate_id")
    }
    labels: Dict[str, Dict[int, dict[str, Any]]] = {}
    for path in _files_for_asset(directory, "labels.jsonl", asset):
        for row in _read_jsonl(path):
            candidate_id = str(row.get("candidate_id") or "")
            expiry = row.get("expiry")
            if not candidate_id or expiry is None:
                continue
            if not _row_matches_asset(row, asset):
                continue
            if asset and wanted_ids and candidate_id not in wanted_ids:
                continue
            labels.setdefault(candidate_id, {})[int(expiry)] = row
    return candidates, labels


def _decision_directory(env: ResearchEnvironment, run: Mapping[str, Any]) -> Path:
    base = Path(env.decision_root) if env.decision_root else Path(env.data_root) / "decisions"
    return base / str(run.get("mode") or "") / str(run.get("run_id") or "")


def _load_decision_journal(
    env: ResearchEnvironment,
    run: Mapping[str, Any],
    asset: Optional[str] = None,
) -> Tuple[List[dict[str, Any]], Dict[str, dict[str, Any]], Path]:
    """Load the run's decision journal and optional forward labels."""
    candidates = [
        _decision_directory(env, run),
    ]
    default_dir = Path(env.data_root) / "decisions" / str(run.get("mode") or "") / str(run.get("run_id") or "")
    if default_dir not in candidates:
        candidates.append(default_dir)
    for directory in candidates:
        files = _files_for_asset(directory, "decisions.jsonl", asset)
        if not files:
            continue
        rows: List[dict[str, Any]] = []
        for path in files:
            for row in _read_jsonl(path):
                if _row_matches_asset(row, asset):
                    rows.append(row)
        wanted_ids = {
            str(row.get("decision_id")) for row in rows if row.get("decision_id")
        }
        labels: Dict[str, dict[str, Any]] = {}
        for label_path in _files_for_asset(directory, "labels.jsonl", asset):
            for row in _read_jsonl(label_path):
                decision_id = str(row.get("decision_id") or "")
                if not decision_id:
                    continue
                if not _row_matches_asset(row, asset):
                    continue
                if asset and wanted_ids and decision_id not in wanted_ids:
                    continue
                labels[decision_id] = row
        return rows, labels, files[0]
    return [], {}, candidates[0] / "decisions.jsonl"


def _decision_matches(
    row: Mapping[str, Any],
    *,
    candidate: Optional[Mapping[str, Any]],
    trade: Optional[Mapping[str, Any]],
    trigger_time: Optional[float],
) -> bool:
    if candidate is not None and candidate.get("candidate_id"):
        if str(row.get("candidate_id") or "") == str(candidate.get("candidate_id")):
            return True
        if not row.get("candidate_id"):
            pass
        else:
            return False
    timestamp = _finite(row.get("timestamp"))
    if timestamp is not None and trigger_time is not None:
        if abs(timestamp - float(trigger_time)) > 2.0:
            return False
    elif trigger_time is not None:
        return False
    context = trade.get("signal_context") if isinstance(trade, Mapping) else None
    context = context if isinstance(context, Mapping) else {}
    expected_direction = (
        context.get("direction")
        or (candidate or {}).get("direction")
        or (trade or {}).get("direction")
    )
    if expected_direction and row.get("direction"):
        if str(row.get("direction")).upper() != str(expected_direction).upper():
            return False
    expected_event = context.get("event_id") or (candidate or {}).get("event_id")
    if expected_event is not None and row.get("event_id") is not None:
        try:
            if int(row["event_id"]) != int(expected_event):
                return False
        except (TypeError, ValueError):
            return False
    expected_reading = (candidate or {}).get("reading")
    if expected_reading and row.get("reading"):
        if str(row.get("reading")) != str(expected_reading):
            return False
    return True


def _pick_decision(
    rows: Sequence[Mapping[str, Any]],
    labels: Mapping[str, Mapping[str, Any]],
    *,
    candidate: Optional[Mapping[str, Any]],
    trade: Optional[Mapping[str, Any]],
    trigger_time: Optional[float],
) -> Optional[dict[str, Any]]:
    if not rows:
        return None
    matches = [
        row
        for row in rows
        if _decision_matches(
            row, candidate=candidate, trade=trade, trigger_time=trigger_time
        )
    ]
    if not matches and candidate is not None and candidate.get("candidate_id"):
        # A journal may exist without candidate linkage; fall back to time/identity.
        matches = [
            row
            for row in rows
            if abs((_finite(row.get("timestamp")) or -1e18) - float(trigger_time or 0.0)) <= 2.0
            and str(row.get("direction") or "").upper()
            == str(candidate.get("direction") or "").upper()
        ]
    if not matches:
        return None
    matches.sort(
        key=lambda row: (
            0 if str(row.get("action") or "") == "take" else 1,
            0
            if candidate is not None
            and candidate.get("candidate_id")
            and str(row.get("candidate_id") or "") == str(candidate.get("candidate_id"))
            else 1,
            abs((_finite(row.get("timestamp")) or 0.0) - float(trigger_time or 0.0)),
            str(row.get("decision_id") or ""),
        )
    )
    chosen = dict(matches[0])
    label = labels.get(str(chosen.get("decision_id") or ""))
    if label:
        chosen["_label"] = dict(label)
    return chosen


def _decision_summary(row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Normalize a decision-journal row for cards and operators."""
    if not isinstance(row, Mapping) or not row:
        return {}
    summary = dict(row)
    scores = summary.get("scores") if isinstance(summary.get("scores"), Mapping) else {}
    manual_score = summary.get("manual_score")
    if manual_score is None:
        manual_score = scores.get("manual_score")
    if manual_score is None and scores.get("total") is not None:
        manual_score = scores.get("total")
    summary["manual_score"] = _finite(manual_score)
    profile = summary.get("profile") if isinstance(summary.get("profile"), Mapping) else {}
    summary["profile_id"] = summary.get("profile_id") or profile.get("profile_id")
    condition = summary.get("condition") if isinstance(summary.get("condition"), Mapping) else {}
    summary["condition_key"] = summary.get("condition_key") or condition.get("key")
    summary["condition_action"] = summary.get("condition_action") or condition.get("action")
    summary["condition_policy"] = summary.get("condition_policy") or condition.get("policy")
    playbook = summary.get("playbook") if isinstance(summary.get("playbook"), Mapping) else {}
    summary["playbook_id"] = summary.get("playbook_id") or playbook.get("id")
    summary["playbook_status"] = summary.get("playbook_status") or playbook.get("status")
    summary["playbook_decision"] = summary.get("playbook_decision") or playbook.get("decision")
    summary["playbook_probability"] = summary.get("playbook_probability") or playbook.get(
        "probability_estimate"
    )
    summary["probability_band"] = summary.get("probability_band") or playbook.get("band")
    label = summary.get("_label") if isinstance(summary.get("_label"), Mapping) else {}
    if label:
        summary["outcome"] = label.get("outcome", label.get("win"))
        summary["label_missing"] = label.get("missing")
        summary["label_price"] = label.get("price")
    return summary


def _candidate_asset_matches(candidate: Mapping[str, Any], asset_input: str, symbol: Optional[str]) -> bool:
    value = candidate.get("asset")
    if not value:
        return True
    token = canonical_asset(value)
    allowed = {canonical_asset(asset_input)}
    if symbol:
        allowed.add(canonical_asset(symbol))
    return token in allowed


def _available_dates(
    env: ResearchEnvironment,
    runs: Sequence[Mapping[str, Any]],
    asset_input: str,
    offset_minutes: int,
    requested_tod: float,
    window: float,
    *,
    include_candidates: bool,
) -> List[str]:
    dates: set[str] = set()
    for run in runs:
        for trade in _merge_trades(run):
            for timestamp in _trade_timestamps(trade):
                if abs(_time_of_day(timestamp, offset_minutes) - requested_tod) <= window:
                    dates.add(_local_date(timestamp, offset_minutes))
        if include_candidates:
            candidates, _ = _load_ledger(env, run, asset_input)
            for candidate in candidates:
                if not _candidate_asset_matches(candidate, asset_input, run.get("symbol")):
                    continue
                timestamp = _finite(candidate.get("timestamp"))
                if timestamp is None:
                    continue
                if abs(_time_of_day(timestamp, offset_minutes) - requested_tod) <= window:
                    dates.add(_local_date(timestamp, offset_minutes))
    return sorted(dates, reverse=True)


def _requested_labels(trade: Optional[Mapping[str, Any]], candidate: Optional[Mapping[str, Any]]) -> List[str]:
    labels: List[str] = []
    if trade:
        labels.append(f"trade_id={trade.get('trade_id')}")
        if trade.get("broker_option_id") is not None:
            labels.append(f"option_id={trade.get('broker_option_id')}")
        labels.append(f"run_id={trade.get('run_id')}")
    if candidate:
        labels.append(f"candidate_id={candidate.get('candidate_id')}")
    return labels


def _candidate_matches_trade(
    candidate: Mapping[str, Any],
    trade: Mapping[str, Any],
    *,
    trigger_timestamp: float,
) -> bool:
    timestamp = _finite(candidate.get("timestamp"))
    if timestamp is None or abs(timestamp - trigger_timestamp) > 2.0:
        return False
    direction = str(candidate.get("direction") or "").upper()
    trade_direction = str(trade.get("direction") or "").upper()
    if direction and trade_direction and direction != trade_direction:
        return False
    context = trade.get("signal_context") if isinstance(trade.get("signal_context"), Mapping) else {}
    expected_event = context.get("event_id")
    if expected_event is not None and candidate.get("event_id") is not None:
        if int(expected_event) != int(candidate["event_id"]):
            return False
    expected_trigger = context.get("trigger_context") or context.get("trigger_level")
    if expected_trigger and candidate.get("trigger_level"):
        if str(expected_trigger) != str(candidate.get("trigger_level")):
            return False
    return True


def _pick_candidate_for_trade(
    candidates: Sequence[Mapping[str, Any]],
    trade: Mapping[str, Any],
) -> Optional[Mapping[str, Any]]:
    context = trade.get("signal_context") if isinstance(trade.get("signal_context"), Mapping) else {}
    trigger = _finite(context.get("signal_timestamp"))
    if trigger is None:
        trigger = _finite(trade.get("entry_time"))
    if trigger is None:
        return None
    matches = [c for c in candidates if _candidate_matches_trade(c, trade, trigger_timestamp=trigger)]
    if not matches:
        direction = str(trade.get("direction") or "").upper()
        matches = [
            c
            for c in candidates
            if abs((_finite(c.get("timestamp")) or -1e18) - trigger) <= 2.0
            and str(c.get("direction") or "").upper() == direction
        ]
    if not matches:
        return None
    matches.sort(
        key=lambda c: (
            0 if c.get("admitted") else 1,
            abs((_finite(c.get("timestamp")) or trigger) - trigger),
            -(float(c.get("filter_probability") or c.get("probability") or 0.0)),
        )
    )
    return matches[0]


def _pick_nearest_candidate(
    candidates: Sequence[Mapping[str, Any]],
    requested: float,
    window: float,
    asset_input: str,
    symbol: Optional[str],
) -> Tuple[Optional[Mapping[str, Any]], List[Mapping[str, Any]]]:
    scored = []
    for candidate in candidates:
        if not _candidate_asset_matches(candidate, asset_input, symbol):
            continue
        timestamp = _finite(candidate.get("timestamp"))
        if timestamp is None:
            continue
        distance = abs(timestamp - requested)
        if distance <= window:
            scored.append((distance, candidate))
    if not scored:
        return None, []
    scored.sort(
        key=lambda item: (
            round(item[0], 3),
            0 if item[1].get("admitted") else 1,
            int(item[1].get("event_id") or 0),
            -(float(item[1].get("filter_probability") or item[1].get("probability") or 0.0)),
        )
    )
    chosen = scored[0][1]
    alternatives = [candidate for _, candidate in scored if candidate is not chosen]
    return chosen, alternatives


def _load_run_ticks(
    run: Mapping[str, Any],
    *,
    start: float,
    end: float,
) -> Tuple[List[dict[str, Any]], str]:
    path = Path(run["dir"]) / "ticks.jsonl"
    ticks: List[dict[str, Any]] = []
    if path.is_file():
        for row in _read_jsonl(path):
            timestamp_ms = _finite(row.get("timestamp_ms"))
            if timestamp_ms is None:
                continue
            timestamp = timestamp_ms / 1000.0
            price = _finite(row.get("price"))
            if price is None or not (start <= timestamp <= end):
                continue
            ticks.append({"timestamp": timestamp, "price": price})
        if ticks:
            ticks.sort(key=lambda tick: tick["timestamp"])
            return ticks, "run_ticks"
    return [], "run_ticks_missing"


def _load_store_ticks(
    env: ResearchEnvironment,
    symbol: str,
    start: float,
    end: float,
) -> Tuple[List[dict[str, Any]], str]:
    directory = Path(env.tick_root) / _safe_asset(symbol)
    if not directory.is_dir():
        return [], "missing"
    start_day = datetime.fromtimestamp(start, tz=timezone.utc).date()
    end_day = datetime.fromtimestamp(end, tz=timezone.utc).date()
    ticks: List[dict[str, Any]] = []
    day = start_day
    while day <= end_day:
        path = directory / f"{day.isoformat()}.csv"
        if path.is_file():
            try:
                with path.open("r", encoding="utf-8", newline="") as handle:
                    reader = csv.DictReader(handle)
                    for row in reader:
                        timestamp_ms = _finite(row.get("received_at_ms"))
                        price = _finite(row.get("price"))
                        if timestamp_ms is None or price is None:
                            continue
                        timestamp = timestamp_ms / 1000.0
                        if start <= timestamp <= end:
                            ticks.append({"timestamp": timestamp, "price": price})
            except OSError:
                continue
        day += timedelta(days=1)
    ticks.sort(key=lambda tick: tick["timestamp"])
    return ticks, "canonical_tick_store" if ticks else "missing"


def _load_ticks(
    env: ResearchEnvironment,
    run: Mapping[str, Any],
    symbol: str,
    start: float,
    end: float,
) -> Tuple[List[dict[str, Any]], str]:
    ticks, source = _load_run_ticks(run, start=start, end=end)
    if ticks:
        return ticks, source
    return _load_store_ticks(env, symbol, start, end)


def _last_at_or_before(ticks: Sequence[Mapping[str, Any]], timestamp: float) -> Optional[Mapping[str, Any]]:
    found: Optional[Mapping[str, Any]] = None
    for tick in ticks:
        if tick["timestamp"] <= timestamp:
            found = tick
        else:
            break
    return found


def _first_at_or_after(ticks: Sequence[Mapping[str, Any]], timestamp: float) -> Optional[Mapping[str, Any]]:
    for tick in ticks:
        if tick["timestamp"] >= timestamp:
            return tick
    return None


def _price_at(ticks: Sequence[Mapping[str, Any]], timestamp: float) -> Optional[float]:
    tick = _last_at_or_before(ticks, timestamp)
    if tick is not None:
        return float(tick["price"])
    first = _first_at_or_after(ticks, timestamp)
    return float(first["price"]) if first is not None else None


def _label_for(
    labels: Mapping[str, Dict[int, dict[str, Any]]],
    candidate_id: str,
    expiry: int = 60,
) -> Optional[dict[str, Any]]:
    return labels.get(candidate_id, {}).get(int(expiry))


def _hypothetical_outcome(
    ticks: Sequence[Mapping[str, Any]],
    timestamp: float,
    entry_price: float,
    direction: str,
    expiry: int = 60,
    *,
    labels: Optional[Mapping[str, Dict[int, dict[str, Any]]]] = None,
    candidate_id: Optional[str] = None,
    max_delay: float = 2.0,
) -> dict[str, Any]:
    if labels is not None and candidate_id:
        label = _label_for(labels, candidate_id, expiry)
        if label is not None and not label.get("missing"):
            price = _finite(label.get("price"))
            delta = _finite(label.get("delta_price"))
            win = label.get("win")
            return {
                "available": True,
                "source": "candidate_ledger_label",
                "expiry_seconds": expiry,
                "label_timestamp": _finite(label.get("label_timestamp")),
                "price": _round(price),
                "delta_price": _round(delta),
                "win": win,
                "label_timestamp_local": format_local(_finite(label.get("label_timestamp")), 0),
            }
    deadline = timestamp + expiry
    tick = _first_at_or_after(ticks, deadline)
    if tick is None or tick["timestamp"] - deadline > max_delay:
        return {
            "available": False,
            "source": "ticks",
            "expiry_seconds": expiry,
            "reason": "no tick within max delay after expiry",
        }
    delta = float(tick["price"]) - float(entry_price)
    side = str(direction or "").upper()
    if abs(delta) < 1e-12:
        win = None
    elif side == "CALL":
        win = delta > 0
    elif side == "PUT":
        win = delta < 0
    else:
        win = None
    return {
        "available": True,
        "source": "ticks",
        "expiry_seconds": expiry,
        "label_timestamp": tick["timestamp"],
        "price": _round(tick["price"]),
        "delta_price": _round(delta),
        "win": win,
    }


def _logistic_attribution(
    model: Any,
    columns: Sequence[str],
    values: Mapping[str, float],
    medians: Mapping[str, float],
) -> Optional[dict[str, Any]]:
    if model is None:
        return None
    scaler = None
    classifier = model
    steps = getattr(model, "steps", None)
    if steps:
        for _, step in steps:
            if hasattr(step, "mean_") and hasattr(step, "scale_"):
                scaler = step
            if hasattr(step, "coef_"):
                classifier = step
    if not hasattr(classifier, "coef_"):
        return None
    raw = [float(values.get(name, medians.get(name, 0.0))) for name in columns]
    if scaler is not None:
        means = [float(v) for v in scaler.mean_]
        scales = [float(v) if abs(float(v)) > 1e-12 else 1.0 for v in scaler.scale_]
        scaled = [(value - means[index]) / scales[index] for index, value in enumerate(raw)]
    else:
        scaled = raw
    coefficients = classifier.coef_
    try:
        first_coefficient = coefficients[0]
        if hasattr(first_coefficient, "__len__") and not isinstance(
            first_coefficient, (str, bytes, dict)
        ):
            coefficients = first_coefficient
    except (TypeError, IndexError):
        pass
    intercept_raw = getattr(classifier, "intercept_", [0.0])
    try:
        intercept = float(intercept_raw[0])
    except (TypeError, IndexError):
        intercept = float(intercept_raw)
    terms = []
    logit = intercept
    for index, name in enumerate(columns):
        if index >= len(coefficients):
            break
        coefficient = float(coefficients[index])
        contribution = coefficient * scaled[index]
        logit += contribution
        terms.append(
            {
                "feature": name,
                "value": _round(raw[index], 6),
                "scaled_value": _round(scaled[index], 6),
                "coefficient": _round(coefficient, 6),
                "contribution": _round(contribution, 6),
            }
        )
    try:
        probability = 1.0 / (1.0 + math.exp(-logit))
    except OverflowError:
        probability = 0.0 if logit < 0 else 1.0
    positive = sorted(terms, key=lambda term: term["contribution"] or 0.0, reverse=True)
    negative = sorted(terms, key=lambda term: term["contribution"] or 0.0)
    return {
        "available": True,
        "method": "logistic_coefficients_x_standardized_values",
        "intercept": _round(intercept, 6),
        "logit": _round(logit, 6),
        "reconstructed_probability": _round(probability, 6),
        "terms": sorted(terms, key=lambda term: abs(term["contribution"] or 0.0), reverse=True),
        "top_positive": [term for term in positive if (term["contribution"] or 0.0) > 0][:6],
        "top_negative": [term for term in negative if (term["contribution"] or 0.0) < 0][:6],
    }


def _model_attribution(
    run: Mapping[str, Any],
    symbol: str,
    candidate: Optional[Mapping[str, Any]],
    signal_context: Mapping[str, Any],
    *,
    directional_probability: Optional[float],
    filter_probability: Optional[float],
) -> dict[str, Any]:
    if candidate is None:
        return {"available": False, "reason": "no candidate ledger row for this trigger"}
    model_features = candidate.get("model_features")
    if not isinstance(model_features, Mapping) or not model_features:
        model_features = candidate.get("v5_features")
    if not isinstance(model_features, Mapping) or not model_features:
        card = candidate.get("context_card") if isinstance(candidate.get("context_card"), Mapping) else {}
        candidate_meta = card.get("candidate") if isinstance(card.get("candidate"), Mapping) else {}
        if str(candidate_meta.get("mode") or "").lower() == "manual":
            return {
                "available": False,
                "reason": (
                    "manual mode uses the context card, pinned profile calibration, "
                    "playbook scorecard, and condition-risk envelope; no trained package attribution"
                ),
            }
        return {"available": False, "reason": "candidate has no model_features or v5_features"}
    meta = run.get("meta") if isinstance(run.get("meta"), Mapping) else {}
    package = meta.get("package") if isinstance(meta.get("package"), Mapping) else {}
    if not package.get("artifact_path"):
        for lane in meta.get("lanes") or []:
            if isinstance(lane, Mapping) and canonical_asset((lane.get("asset") or {}).get("symbol")) == canonical_asset(symbol):
                if isinstance(lane.get("package"), Mapping):
                    package = lane["package"]
                    break
    artifact = Path(str(package.get("artifact_path") or ""))
    metadata = _read_json(artifact / "metadata.json")
    result: dict[str, Any] = {
        "available": False,
        "package": {
            "version": package.get("version") or signal_context.get("package_version") or metadata.get("version"),
            "manifest": package.get("manifest"),
            "artifact_path": package.get("artifact_path"),
            "promotion_scope": package.get("promotion_scope"),
        },
        "directional": None,
        "filter": None,
    }
    if not metadata:
        result["reason"] = "package metadata not found"
        return result
    result["package"].update(
        {
            "artifact_schema_version": metadata.get("artifact_schema_version"),
            "model_generation": metadata.get("model_generation")
            or ("v5" if metadata.get("artifact_schema_version") == 8 else "v4"),
            "candidate_policy": metadata.get("candidate_policy"),
            "feature_schema_version": metadata.get("feature_schema_version"),
            "directional_feature_schema_version": metadata.get("directional_feature_schema_version"),
            "filter_feature_schema_version": metadata.get("filter_feature_schema_version"),
            "created_at": metadata.get("created_at"),
        }
    )
    try:
        import joblib

        directional_model = joblib.load(artifact / "directional_60s.joblib")
        filter_model = joblib.load(artifact / "filter.joblib")
    except Exception as exc:  # pragma: no cover - missing artifacts are data-dependent
        result["reason"] = f"could not load package models: {exc}"
        return result

    directional_pre = (metadata.get("directional") or {}).get("preprocessor") or {}
    directional_columns = list(directional_pre.get("feature_columns") or metadata.get("directional_feature_names") or [])
    directional_medians = dict(directional_pre.get("medians") or {})
    values: Dict[str, float] = {}
    for column in directional_columns:
        if column.startswith("asset::"):
            values[column] = 1.0 if column == f"asset::{symbol}" else 0.0
        elif column in model_features and model_features[column] is not None:
            values[column] = float(model_features[column])
        else:
            values[column] = float(directional_medians.get(column, 0.0))
    directional_attr = _logistic_attribution(
        directional_model, directional_columns, values, directional_medians
    )

    filter_pre = (metadata.get("filter") or {}).get("preprocessor") or {}
    filter_columns = list(filter_pre.get("feature_columns") or [])
    filter_medians = dict(filter_pre.get("medians") or {})
    filter_values: Dict[str, float] = {}
    prob = _finite(directional_probability) or 0.0
    for column in filter_columns:
        if column.startswith("asset::"):
            filter_values[column] = 1.0 if column == f"asset::{symbol}" else 0.0
        elif column == "m1_win_probability":
            filter_values[column] = prob
        elif column == "m1_margin":
            filter_values[column] = abs(prob - 0.5)
        elif column in model_features and model_features[column] is not None:
            filter_values[column] = float(model_features[column])
        else:
            filter_values[column] = float(filter_medians.get(column, 0.0))
    filter_attr = _logistic_attribution(
        filter_model, filter_columns, filter_values, filter_medians
    )
    if filter_attr is not None and filter_attr.get("reconstructed_probability") is not None:
        filter_attr["recorded_raw_filter_probability"] = _round(filter_probability)
    result["directional"] = directional_attr
    result["filter"] = filter_attr
    result["available"] = directional_attr is not None or filter_attr is not None
    return result


def _friendly_feature(name: str) -> str:
    labels = {
        "path_favorable_3_atr3": "3-tick favorable move (ATR3)",
        "path_approach_3_atr3": "3-tick approach move (ATR3)",
        "path_favorable_3_atr7": "3-tick favorable move (ATR7)",
        "path_approach_3_atr7": "3-tick approach move (ATR7)",
        "path_velocity_3_atr3_s": "3-tick velocity (ATR3/s)",
        "path_acceleration_3_atr3": "3-tick acceleration (ATR3)",
        "path_jerk_3_atr3": "3-tick jerk (ATR3)",
        "path_spike_4_atr3": "4-tick spike (ATR3)",
        "path_efficiency_favorable": "path efficiency (favorable)",
        "path_monotonic_favorable": "monotonic favorable ticks",
        "path_reversal_count": "path reversal count",
        "path_max_adverse_excursion_atr3": "max adverse path excursion",
        "path_max_favorable_excursion_atr3": "max favorable path excursion",
        "side_call": "CALL side",
        "side_put": "PUT side",
        "reading_rotation": "rotation reading",
        "reading_continuation": "continuation reading",
        "event_id_1": "event 1",
        "event_id_2": "event 2",
        "event_id_3": "event 3",
        "event_id_4": "event 4",
        "event_id_5": "event 5",
    }
    if name in labels:
        return labels[name]
    if name.startswith("trigger_"):
        return name.replace("trigger_", "trigger ")
    if name.startswith("asset::"):
        return f"asset one-hot ({name.split('::', 1)[1]})"
    return name.replace("_", " ")


def _build_tick_walk(
    ticks: Sequence[Mapping[str, Any]],
    *,
    trigger_time: float,
    entry_price: float,
    side: str,
    direction_is_call: bool,
    tick_walk_seconds: int,
    path_ticks: Sequence[Mapping[str, Any]],
    levels: Mapping[str, Any],
    during: Mapping[str, Any],
    outcome: Optional[str],
    same_trigger: Sequence[Mapping[str, Any]],
    trend_changes: Mapping[str, Any],
    offset_minutes: int,
) -> dict[str, Any]:
    start_time = trigger_time - float(tick_walk_seconds)
    window = [tick for tick in ticks if start_time <= tick["timestamp"] <= trigger_time]
    if not window:
        return {
            "available": False,
            "window_seconds": int(tick_walk_seconds),
            "summary": f"No tick data in the {int(tick_walk_seconds)}s before the trigger.",
        }
    start_tick = _last_at_or_before(ticks, start_time) or window[0]
    start_price = float(start_tick["price"])
    end_price = float(_price_at(window, trigger_time) or window[-1]["price"])
    prices = [float(tick["price"]) for tick in window] + [start_price]
    high = max(prices)
    low = min(prices)
    net = end_price - start_price
    range_span = high - low
    range_pos = (end_price - low) / range_span if range_span > 0 else 0.5

    sample_offsets = [-180, -150, -120, -90, -60, -30, 0]
    samples = []
    for offset in sample_offsets:
        if offset < -int(tick_walk_seconds):
            continue
        timestamp = trigger_time + offset
        price = _price_at(window, timestamp)
        if price is None:
            continue
        samples.append(
            {
                "offset_seconds": offset,
                "timestamp": timestamp,
                "local": format_local(timestamp, offset_minutes, ms=False),
                "price": _round(price),
            }
        )
    segment_changes: List[Tuple[int, float]] = []
    for left, right in zip(samples, samples[1:]):
        delta = float(right["price"]) - float(left["price"])
        segment_changes.append((int(right["offset_seconds"]), delta))
    down_segments = sum(1 for _, delta in segment_changes if delta < -0.01)
    up_segments = sum(1 for _, delta in segment_changes if delta > 0.01)
    final_30 = next((delta for offset, delta in segment_changes if offset == 0), None)
    final_30_start = next((sample for sample in samples if sample["offset_seconds"] == -30), None)
    if final_30 is None and final_30_start is not None:
        final_30 = end_price - float(final_30_start["price"])
    if abs(net) <= max(0.05, 0.15 * range_span):
        trend_word = "ranged"
    elif net < 0:
        trend_word = "drifted lower" if up_segments >= 2 else "sold off"
        if down_segments >= 3 and up_segments <= 1:
            trend_word = "sold off persistently"
    else:
        trend_word = "drifted higher" if down_segments >= 2 else "rallied"
        if up_segments >= 3 and down_segments <= 1:
            trend_word = "rallied persistently"

    path_prices = [float(tick["price"]) for tick in path_ticks if _finite(tick.get("price")) is not None]
    path_change = (path_prices[-1] - path_prices[0]) if len(path_prices) >= 2 else None
    atr = _finite(levels.get("atr_7")) or 0.0
    mfe = _finite(during.get("mfe_points"))
    mae = _finite(during.get("mae_points"))
    ticks_above = int(during.get("ticks_above_entry") or 0)
    ticks_during = int(during.get("ticks_during") or 0)

    trailing = []
    if final_30 is not None:
        direction_word = "dropped" if final_30 < 0 else "rose" if final_30 > 0 else "was flat"
        trailing.append(f"the final 30s {direction_word} {abs(final_30):+.2f} points".replace("+", ""))
    sentences = []
    sentences.append(
        f"Over the past {int(tick_walk_seconds)}s before the trigger, price {trend_word} "
        f"from {start_price:.2f} to {end_price:.2f} ({net:+.2f} points), "
        f"trading between {low:.2f} and {high:.2f}; the trigger was {range_pos * 100:.0f}% up that range."
    )
    if trailing:
        sentences[-1] = sentences[-1][:-1] + f", and {' ; '.join(trailing)}."
    if path_change is not None:
        sentences.append(
            f"The last five ticks moved {path_change:+.2f} points into the trigger."
        )

    reading = str(during.get("reading") or "").lower()
    against_trend = (side == "CALL" and net < -max(0.05, 0.15 * range_span)) or (
        side == "PUT" and net > max(0.05, 0.15 * range_span)
    )
    tiny_favorable = (
        mfe is not None
        and mfe <= max(0.05, 0.25 * atr if atr > 0 else 0.05)
    )
    significant_adverse = mae is not None and mae >= max(0.2, 0.5 * atr if atr > 0 else 0.2)
    if reading == "rotation" and against_trend:
        trend_name = "selloff" if net < 0 else "rally"
        sentences.append(
            f"In other words, the model treated a tiny pause in a {trend_name} as a mean-reversion "
            f"{'bounce' if side == 'CALL' else 'pullback'}."
        )
    elif reading == "continuation":
        sentences.append(
            f"The model read the path as continuation in the direction of the move ({side})."
        )
    if outcome == "loss" and tiny_favorable and significant_adverse:
        if against_trend:
            sentences.append(
                "The bounce failed immediately at the trigger price, and the move continued against the trade."
                if side == "CALL"
                else "The pullback failed immediately at the trigger price, and the move continued against the trade."
            )
        else:
            sentences.append("Price never moved meaningfully in favor and finished against the entry.")
    elif outcome == "win":
        sentences.append(
            f"Price moved up to {mfe:.2f} points in favor before settling as a win."
            if mfe is not None
            else "The trade settled as a win."
        )
    elif outcome == "loss":
        sentences.append(
            f"Price moved only {mfe:.2f} points in favor and {mae:.2f} points against before settling as a loss."
            if mfe is not None and mae is not None
            else "The trade settled as a loss."
        )
    if ticks_during and outcome is not None:
        sentences.append(
            f"During the contract it traded above entry on {ticks_above}/{ticks_during} ticks "
            f"(max favorable {mfe:+.2f}, max adverse {mae:+.2f})."
            if mfe is not None and mae is not None
            else f"During the contract it traded above entry on {ticks_above}/{ticks_during} ticks."
        )

    opposite = None
    chosen_side = side
    for item in same_trigger:
        item_side = str(item.get("direction") or "").upper()
        if item_side and item_side != chosen_side and not item.get("admitted"):
            opposite = item
            break
    if opposite is not None:
        p_dir = _finite(opposite.get("directional_probability"))
        p_filter = _finite(opposite.get("filter_probability"))
        probability_text = (
            f"{p_dir:.4f} directional probability (filter {p_filter:.4f})"
            if p_dir is not None and p_filter is not None
            else f"{p_dir:.4f}" if p_dir is not None
            else f"{p_filter:.4f}" if p_filter is not None
            else "a below-threshold probability"
        )
        outcome_text = ""
        if opposite.get("hypothetical_win") is True and outcome == "loss":
            outcome_text = ", so the model actively chose the losing side of that move."
        elif opposite.get("hypothetical_win") is True:
            outcome_text = "."
        elif opposite.get("hypothetical_win") is False:
            outcome_text = "; the chosen side was right on this one."
        sentences.append(
            f"The rejected {opposite.get('direction')} {opposite.get('reading') or ''} candidate on the same tick "
            f"had only {probability_text}{outcome_text}".replace("  ", " ")
        )

    return {
        "available": True,
        "window_seconds": int(tick_walk_seconds),
        "start_time": start_time,
        "end_time": trigger_time,
        "start_time_local": format_local(start_time, offset_minutes),
        "start_time_utc": format_utc(start_time),
        "start_price": _round(start_price),
        "end_price": _round(end_price),
        "high": _round(high),
        "low": _round(low),
        "net_change": _round(net),
        "range": _round(range_span),
        "range_position": _round(range_pos, 6),
        "trend": trend_word,
        "segment_changes": [
            {"offset_seconds": offset, "change": _round(delta)} for offset, delta in segment_changes
        ],
        "final_30s_change": _round(final_30),
        "path_change": _round(path_change),
        "samples": samples,
        "summary": " ".join(sentences),
    }


def _minute_bars(
    ticks: Sequence[Mapping[str, Any]],
    start: float,
    end: float,
    offset_minutes: int,
) -> List[dict[str, Any]]:
    buckets: "OrderedDict[int, dict[str, Any]]" = OrderedDict()
    for tick in ticks:
        timestamp = tick["timestamp"]
        if timestamp < start or timestamp > end:
            continue
        key = int(timestamp // 60) * 60
        bar = buckets.setdefault(
            key,
            {
                "start": float(key),
                "open": tick["price"],
                "high": tick["price"],
                "low": tick["price"],
                "close": tick["price"],
                "ticks": 0,
            },
        )
        price = float(tick["price"])
        bar["high"] = max(bar["high"], price)
        bar["low"] = min(bar["low"], price)
        bar["close"] = price
        bar["ticks"] += 1
    bars = []
    for bar in buckets.values():
        bars.append(
            {
                "utc": datetime.fromtimestamp(bar["start"], tz=timezone.utc).strftime("%H:%M"),
                "local": datetime.fromtimestamp(bar["start"], tz=_zone(offset_minutes)).strftime("%H:%M"),
                "open": _round(bar["open"], 4),
                "high": _round(bar["high"], 4),
                "low": _round(bar["low"], 4),
                "close": _round(bar["close"], 4),
                "range": _round(bar["high"] - bar["low"], 4),
                "ticks": bar["ticks"],
            }
        )
    return bars


def _session_bucket(epoch: float) -> str:
    hour = datetime.fromtimestamp(epoch, tz=timezone.utc).hour
    for name, start, end in HOUR_BUCKETS:
        if start <= hour < end:
            return name
    return "late"


def _schedule_status(meta: Mapping[str, Any], epoch: float, offset_minutes: int) -> dict[str, Any]:
    schedule = None
    settings = meta.get("settings")
    if isinstance(settings, Mapping):
        asset = settings.get("asset")
        if isinstance(asset, Mapping) and isinstance(asset.get("schedule"), Mapping):
            schedule = asset["schedule"]
    if schedule is None:
        return {"available": False}
    offset = int(schedule.get("offset_minutes", offset_minutes))
    local = datetime.fromtimestamp(epoch, tz=_zone(offset))
    seconds = local.hour * 3600 + local.minute * 60 + local.second
    weekly = schedule.get("weekly") or []
    is_open = False
    remaining = None
    if local.weekday() < len(weekly):
        for start, end in weekly[local.weekday()]:
            if int(start) <= seconds < int(end):
                is_open = True
                remaining = int(end) - seconds
                break
    buffer_seconds = float(schedule.get("entry_buffer_seconds", 60.0))
    entry_allowed = bool(is_open and remaining is not None and remaining >= buffer_seconds)
    return {
        "available": True,
        "timezone": zone_label(offset),
        "weekday": local.strftime("%a").lower(),
        "local_time": local.strftime("%H:%M:%S"),
        "is_open": is_open,
        "seconds_to_close": remaining,
        "entry_buffer_seconds": buffer_seconds,
        "entry_allowed": entry_allowed,
    }


def _journal_events(
    data_root: Path,
    option_id: Any,
    request_id: Any,
) -> List[dict[str, Any]]:
    if option_id is None and request_id is None:
        return []
    directory = Path(data_root) / "trade"
    if not directory.is_dir():
        return []
    events: List[dict[str, Any]] = []
    for path in sorted(directory.glob("*.jsonl")):
        for row in _read_jsonl(path):
            match_opt = option_id is not None and str(row.get("option_id")) == str(option_id)
            match_req = request_id is not None and str(row.get("request_id")) == str(request_id)
            if not (match_opt or match_req):
                continue
            events.append(
                {
                    "file": path.name,
                    "t": row.get("t"),
                    "event": row.get("event"),
                    "request_id": row.get("request_id"),
                    "option_id": row.get("option_id"),
                    "stake": row.get("stake"),
                    "price": row.get("price") if row.get("price") is not None else row.get("open_price"),
                    "payout": row.get("payout"),
                    "result": row.get("result"),
                    "profit": row.get("profit"),
                    "net": row.get("net"),
                }
            )
    return events


def _execution_audit(
    trade: Optional[Mapping[str, Any]],
    *,
    entry_time: float,
    expiry_time: float,
    entry_price: float,
    exit_price: Optional[float],
    signal_entry_price: Optional[float],
    signal_timestamp: Optional[float],
    levels: Mapping[str, Any],
    data_root: Path,
    offset_minutes: int,
) -> dict[str, Any]:
    if trade is None:
        return {
            "available": False,
            "kind": "candidate_only",
            "note": "No broker order was recorded for this candidate; execution audit is not applicable.",
            "expected_expiry_seconds": 60,
            "hypothetical_expiry_time_local": format_local(expiry_time, offset_minutes),
            "hypothetical_expiry_time_utc": format_utc(expiry_time),
        }
    context = trade.get("signal_context") if isinstance(trade.get("signal_context"), Mapping) else {}
    raw_settlement = trade.get("settlement_raw") if isinstance(trade.get("settlement_raw"), Mapping) else {}
    raw_open = trade.get("open_raw") if isinstance(trade.get("open_raw"), Mapping) else {}
    request_id = trade.get("broker_request_id") or context.get("request_id")
    option_id = trade.get("broker_option_id")
    broker_created = _finite(trade.get("broker_created"))
    broker_expiry = _finite(trade.get("broker_expiry"))
    settlement_time = _finite(trade.get("settlement_time"))
    fill_slippage = (
        float(entry_price) - float(signal_entry_price)
        if signal_entry_price is not None
        else None
    )
    atr = _finite(levels.get("atr_7"))
    slippage_tolerance = max(0.05, 0.25 * atr) if atr else 0.05
    anomalies: List[str] = []
    checks: List[dict[str, Any]] = []

    def add_check(name: str, status: str, detail: str) -> None:
        checks.append({"check": name, "status": status, "detail": detail})
        if status == "warn":
            anomalies.append(f"{name}: {detail}")

    if fill_slippage is not None:
        ok = abs(fill_slippage) <= slippage_tolerance
        add_check(
            "fill_vs_signal",
            "ok" if ok else "warn",
            f"signal {signal_entry_price:.4f} -> broker fill {entry_price:.4f} "
            f"({fill_slippage:+.4f} points)",
        )
    if broker_created is not None and broker_expiry is not None:
        duration = broker_expiry - broker_created
        add_check(
            "broker_duration",
            "ok" if abs(duration - 60.0) < 1e-6 else "warn",
            f"broker exp - created = {duration:.3f}s (expected 60s)",
        )
    if broker_created is not None and entry_time:
        created_vs_entry = broker_created - entry_time
        add_check(
            "created_vs_entry_time",
            "ok" if abs(created_vs_entry) <= 2.0 else "warn",
            f"broker created - entry_time = {created_vs_entry:+.3f}s",
        )
    if signal_timestamp is not None and broker_created is not None:
        latency = broker_created - signal_timestamp
        add_check(
            "signal_to_broker_created",
            "ok" if latency <= 2.0 else "warn",
            f"{latency:+.3f}s from signal timestamp to broker created",
        )
    if settlement_time is not None and expiry_time:
        settle_latency = settlement_time - expiry_time
        add_check(
            "settlement_latency",
            "ok" if -1.0 <= settle_latency <= 10.0 else "warn",
            f"settlement arrived {settle_latency:+.3f}s after expiry",
        )
    outcome = trade.get("outcome")
    profit = _finite(trade.get("profit"))
    if outcome is not None and profit is not None:
        consistent = (
            (outcome == "win" and profit > 0)
            or (outcome == "loss" and profit < 0)
            or (outcome == "draw" and abs(profit) < 1e-9)
        )
        add_check(
            "broker_outcome_vs_profit",
            "ok" if consistent else "warn",
            f"outcome={outcome}, profit={profit:+.2f}",
        )
    if exit_price is not None and expiry_time:
        last_tick_price = None  # populated by caller if available; audit stays broker-first
    late_seconds = _finite(trade.get("late_seconds"))
    if late_seconds is not None and late_seconds > 0:
        add_check("late_settlement_window", "warn", f"late_seconds={late_seconds:.3f}")

    journal = _journal_events(data_root, option_id, request_id)
    if journal:
        kinds = [str(item.get("event")) for item in journal]
        add_check("broker_journal", "ok", f"matched {len(journal)} journal entries ({', '.join(kinds)})")
    else:
        add_check("broker_journal", "info", "no matching entries found in data/trade/*.jsonl")

    if outcome == "win":
        verdict = "WIN"
    elif outcome == "loss":
        verdict = "LOSS"
    elif outcome == "draw":
        verdict = "DRAW"
    else:
        verdict = "UNRESOLVED"

    return {
        "available": True,
        "kind": "broker_trade",
        "verdict": verdict,
        "request_id": request_id,
        "option_id": option_id,
        "balance_id": raw_settlement.get("balance_id") or raw_open.get("balance_id"),
        "broker_created": broker_created,
        "broker_expiry": broker_expiry,
        "signal_to_fill_seconds": _round(
            (float(entry_time) - float(signal_timestamp)) if signal_timestamp is not None else None, 3
        ),
        "fill_slippage_points": _round(fill_slippage),
        "settlement_time": settlement_time,
        "settlement_source": trade.get("settlement_source"),
        "stake": _finite(trade.get("stake")),
        "payout": _finite(trade.get("payout")),
        "profit": profit,
        "late_seconds": late_seconds,
        "entry_time_local": format_local(entry_time, offset_minutes),
        "entry_time_utc": format_utc(entry_time),
        "expiry_time_local": format_local(expiry_time, offset_minutes),
        "expiry_time_utc": format_utc(expiry_time),
        "broker_created_local": format_local(broker_created, offset_minutes),
        "broker_expiry_local": format_local(broker_expiry, offset_minutes),
        "settlement_time_local": format_local(settlement_time, offset_minutes),
        "settlement_raw": raw_settlement,
        "open_raw": raw_open,
        "journal_events": journal,
        "checks": checks,
        "anomalies": anomalies,
        "clean": not anomalies,
    }


def _analog_stats(records: Sequence[Mapping[str, Any]], payout: float) -> dict[str, Any]:
    count = len(records)
    if not count:
        return {"trades": 0}
    wins = sum(1 for record in records if record.get("win") is True)
    losses = count - wins
    pnl = wins * payout - losses
    low, high = wilson_interval(wins, count)
    return {
        "trades": count,
        "wins": wins,
        "losses": losses,
        "win_rate": _round(wins / count, 6),
        "ci95": [_round(low, 6), _round(high, 6)],
        "pnl_stake1": _round(pnl, 4),
        "ev_per_trade": _round(pnl / count, 6),
    }


def _find_eval_files(datasets_root: Path, symbol: str) -> List[Path]:
    root = Path(datasets_root)
    if not root.is_dir():
        return []
    token = canonical_asset(symbol)
    asset_dir = next(
        (
            child
            for child in sorted(root.iterdir())
            if child.is_dir() and canonical_asset(child.name) == token
        ),
        None,
    )
    if asset_dir is None:
        return []
    return sorted(asset_dir.rglob("eval_*.json"))


def _historical_analogs(
    env: ResearchEnvironment,
    symbol: str,
    *,
    event_id: Any,
    reading: Any,
    side: Any,
    trigger_level: Any,
    probability: Optional[float],
    chain: str,
) -> dict[str, Any]:
    files = _find_eval_files(env.datasets_root, symbol)
    if not files:
        return {"available": False, "reason": "no eval_*.json artifacts found", "matches": []}
    matches: List[dict[str, Any]] = []
    bucket_floor = math.floor(float(probability) * 20.0) / 20.0 if probability is not None else None
    for path in files:
        name_lower = path.name.lower()
        if chain and chain != "none" and chain.lower() in name_lower:
            pass
        elif chain and chain != "none" and chain.lower() not in name_lower:
            # The default chainless evaluation is chainG; skip other named chains.
            if any(other.lower() in name_lower for other in chain_names() if other != "none"):
                continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        payload_chain = payload.get("reentry_chain") or (payload.get("placement") or {}).get("reentry_chain")
        if chain and chain != "none" and str(payload_chain or "") != chain:
            continue
        records = payload.get("candidate_records")
        if not isinstance(records, list) or not records:
            continue
        payout = float(payload.get("payout_rate") or 0.86)
        placed = [record for record in records if record.get("placement") == "placed"]
        setup = [
            record
            for record in placed
            if record.get("event_id") == event_id
            and str(record.get("reading") or "") == str(reading or "")
            and int(record.get("side") or 0) == (1 if str(side).upper() == "CALL" else -1)
            and str(record.get("trigger_level") or "") == str(trigger_level or "")
        ]
        bucket = []
        if bucket_floor is not None:
            bucket = [
                record
                for record in setup
                if record.get("probability") is not None
                and bucket_floor - 1e-12 <= float(record["probability"]) < bucket_floor + 0.05 + 1e-12
            ]
        if "train" in name_lower:
            kind = "training (in-sample)"
        elif "live" in name_lower:
            kind = "live"
        elif "holdout" in name_lower or "dec11" in name_lower:
            kind = "out-of-sample holdout"
        else:
            kind = "evaluation"
        matches.append(
            {
                "file": str(path),
                "name": path.stem,
                "kind": kind,
                "chain": payload_chain,
                "payout_rate": payout,
                "sessions": payload.get("sessions"),
                "version": payload.get("version"),
                "same_setup": _analog_stats(setup, payout),
                "probability_bucket": {
                    "low": _round(bucket_floor, 2),
                    "high": _round(bucket_floor + 0.05, 2) if bucket_floor is not None else None,
                    **_analog_stats(bucket, payout),
                },
            }
        )
    return {"available": bool(matches), "chain": chain, "matches": matches}


def _chain_info(
    sequence: Optional[Mapping[str, Any]],
    *,
    side: str,
    event_id: Any,
    trigger_level: Any,
    probability: Optional[float],
    filter_probability: Optional[float],
) -> dict[str, Any]:
    if not isinstance(sequence, Mapping):
        return {"available": False}
    chain = str(sequence.get("chain") or "none")
    losses = int(sequence.get("consecutive_losses") or 0)
    requirements = requirements_at(chain, losses)
    requirement_dict = {
        "opposite_side": requirements.opposite_side,
        "different_event": requirements.different_event,
        "different_trigger": requirements.different_trigger,
        "min_probability": requirements.min_probability,
        "min_raw_score": requirements.min_raw_score,
        "shadow_wins": requirements.shadow_wins,
    }
    failure = None
    if chain != "none":
        failure = check_candidate(
            requirements,
            side=1 if str(side).upper() == "CALL" else -1,
            event_id=int(event_id or 0),
            trigger_level=str(trigger_level or ""),
            probability=float(probability or 0.0),
            raw_score=float(filter_probability if filter_probability is not None else probability or 0.0),
            last_side=sequence.get("last_side"),
            last_event_id=sequence.get("last_event_id"),
            last_trigger_level=sequence.get("last_trigger_level"),
        )
    return {
        "available": True,
        "chain": chain,
        "consecutive_losses": losses,
        "last_outcome": sequence.get("last_outcome"),
        "last_side": sequence.get("last_side"),
        "last_event_id": sequence.get("last_event_id"),
        "last_trigger_level": sequence.get("last_trigger_level"),
        "shadow_active": bool(sequence.get("shadow_active")),
        "shadow_wins": int(sequence.get("shadow_wins") or 0),
        "shadow_required": int(sequence.get("shadow_required") or 0),
        "requirements_at_streak": requirement_dict,
        "would_fail_requirement": failure,
        "admission_note": (
            "no re-entry requirement is active at this loss streak"
            if not any(requirement_dict.values())
            else (
                f"re-entry requirement would reject this candidate: {failure}"
                if failure
                else "candidate satisfies the active re-entry requirements"
            )
        ),
    }


def _build_result(
    *,
    env: ResearchEnvironment,
    runs: Sequence[Mapping[str, Any]],
    asset_input: str,
    time_text: str,
    requested_epoch: float,
    offset_minutes: int,
    symbol: str,
    candidate_only: bool,
    trade: Optional[Mapping[str, Any]],
    candidate: Optional[Mapping[str, Any]],
    alternatives: Sequence[Mapping[str, Any]],
    window: float,
    tick_walk_seconds: int,
    context_minutes: int,
    post_seconds: int,
    compare: bool,
) -> dict[str, Any]:
    run = trade["_run"] if trade is not None else (candidate["_run"] if candidate and candidate.get("_run") else None)
    if run is None:
        raise ReconstructionError("internal error: no run attached to resolved item")
    candidates, labels = _load_ledger(env, run, asset_input)
    signals = _read_jsonl(Path(run["dir"]) / "signals.jsonl")
    trade_context = trade.get("signal_context") if trade and isinstance(trade.get("signal_context"), Mapping) else {}
    trigger_time = _finite(
        (candidate or {}).get("timestamp")
        or trade_context.get("signal_timestamp")
        or (trade or {}).get("entry_time")
    )
    if trigger_time is None:
        raise ReconstructionError("resolved item has no timestamp")
    if trade is not None:
        entry_time = _finite(trade.get("entry_time")) or trigger_time
        entry_price = _finite(trade.get("entry_price"))
        expiry_time = _finite(trade.get("expiry_time")) or (entry_time + 60.0)
        side = str(trade.get("direction") or "").upper()
        trade_id = trade.get("trade_id")
        option_id = trade.get("broker_option_id")
    else:
        entry_time = trigger_time
        entry_price = _finite((candidate or {}).get("entry_price"))
        expiry_time = entry_time + 60.0
        side = str((candidate or {}).get("direction") or "").upper()
        trade_id = None
        option_id = None
    if entry_price is None:
        raise ReconstructionError("resolved item has no entry price")

    # Find the matching signal row (used for levels and snapshot context).
    signal_row: Optional[Mapping[str, Any]] = None
    if signals:
        signal_context_ts = _finite(trade_context.get("signal_timestamp")) or trigger_time
        best_score = None
        for row in signals:
            timestamp = _finite(row.get("timestamp"))
            if timestamp is None:
                continue
            distance = abs(timestamp - signal_context_ts)
            if distance > 2.0:
                continue
            row_direction = str(row.get("direction") or "").upper()
            same_direction = row_direction == side
            row_event = (row.get("context") or {}).get("event_id")
            same_event = row_event is None or candidate is None or row_event == candidate.get("event_id")
            score = (0 if same_direction else 1, 0 if same_event else 1, distance)
            if best_score is None or score < best_score:
                best_score = score
                signal_row = row
    signal_ctx = dict(signal_row.get("context") or {}) if signal_row else {}
    # Signal context keys not present in the candidate fall back to trade context.
    for key, value in trade_context.items():
        signal_ctx.setdefault(key, value)

    context_card_raw = (
        (candidate or {}).get("context_card")
        or signal_ctx.get("context_card")
        or ((trade or {}).get("signal_context") or {}).get("context_card")
    )
    card_candidate = (
        context_card_raw.get("candidate")
        if isinstance(context_card_raw, Mapping)
        and isinstance(context_card_raw.get("candidate"), Mapping)
        else {}
    )
    card_opinion = (
        context_card_raw.get("model_opinion")
        if isinstance(context_card_raw, Mapping)
        and isinstance(context_card_raw.get("model_opinion"), Mapping)
        else {}
    )
    decision_rows, decision_labels, decision_path = _load_decision_journal(env, run, asset_input)
    selected_decision = _pick_decision(
        decision_rows,
        decision_labels,
        candidate=candidate,
        trade=trade,
        trigger_time=trigger_time,
    )
    decision_summary = _decision_summary(selected_decision)
    engine_mode = str(
        decision_summary.get("engine_mode")
        or card_candidate.get("mode")
        or (
            "manual"
            if isinstance(card_opinion.get("manual"), Mapping) and card_opinion.get("manual")
            else "trained"
            if isinstance(card_opinion.get("trained"), Mapping) and card_opinion.get("trained")
            else signal_ctx.get("mode")
            or ""
        )
    ).lower()
    decision_source = str(
        decision_summary.get("decision_source")
        or (
            "manual_rubric"
            if engine_mode == "manual"
            else "trained_model"
            if engine_mode == "trained"
            else ""
        )
    )
    manual_opinion = (
        card_opinion.get("manual")
        if isinstance(card_opinion.get("manual"), Mapping)
        else {}
    )

    event_id = (candidate or {}).get("event_id") or signal_ctx.get("event_id")
    reading = (candidate or {}).get("reading") or signal_ctx.get("reading")
    trigger_level = (candidate or {}).get("trigger_level") or signal_ctx.get("trigger_level")
    event_name = signal_ctx.get("event_name")
    if event_name is None and event_id is not None:
        try:
            event_name = EVENT_NAMES.get(int(event_id))
        except (TypeError, ValueError):
            event_name = None
    levels = dict((candidate or {}).get("levels") or signal_ctx.get("levels") or {})
    directional_probability = _finite(
        (candidate or {}).get("directional_probability")
        if (candidate or {}).get("directional_probability") is not None
        else signal_ctx.get("directional_win_probability")
    )
    filter_probability = _finite(
        (candidate or {}).get("filter_probability")
        if (candidate or {}).get("filter_probability") is not None
        else signal_ctx.get("filter_calibrated_probability", signal_ctx.get("filter_probability"))
    )
    if filter_probability is None and engine_mode != "manual":
        filter_probability = _finite(trade_context.get("confidence"))
    filter_raw = _finite(
        (candidate or {}).get("filter_raw_score")
        if (candidate or {}).get("filter_raw_score") is not None
        else signal_ctx.get("filter_raw_score")
    )
    if engine_mode == "manual":
        filter_probability = None
        filter_raw = None
    decision_probability = _finite(decision_summary.get("manual_probability"))
    manual_probability = (
        decision_probability if engine_mode == "manual" else None
    )
    if manual_probability is None and engine_mode == "manual":
        manual_probability = _finite((candidate or {}).get("probability"))
    if manual_probability is None and engine_mode == "manual":
        manual_probability = _finite(manual_opinion.get("probability"))
    if manual_probability is None and engine_mode == "manual":
        manual_probability = _finite(trade_context.get("confidence"))
    manual_score = _finite(decision_summary.get("manual_score"))
    if manual_score is None and isinstance(manual_opinion, Mapping):
        manual_score = _finite(manual_opinion.get("score"))
    threshold = _finite(
        (candidate or {}).get("min_score")
        if engine_mode != "manual" and (candidate or {}).get("min_score") is not None
        else signal_ctx.get("filter_threshold")
    )
    if engine_mode == "manual":
        threshold = None
    payout_rate = _finite(signal_ctx.get("payout_rate"))
    if payout_rate is None and trade is not None:
        payout_rate = _finite(trade.get("payout"))
    if payout_rate is None:
        payout_rate = 0.86
    expected_value = _finite(signal_ctx.get("expected_value"))
    if expected_value is None and engine_mode == "manual" and manual_probability is not None:
        expected_value = manual_probability * (1.0 + payout_rate) - 1.0
    if expected_value is None and filter_probability is not None:
        expected_value = filter_probability * payout_rate - (1.0 - filter_probability)
    sequence = (candidate or {}).get("sequence") or signal_ctx.get("reentry_sequence_before")
    if sequence is None and isinstance(trade_context.get("sequence"), Mapping):
        sequence = trade_context.get("sequence")
    chain = str((sequence or {}).get("chain") or (candidate or {}).get("reentry_chain") or signal_ctx.get("reentry_chain") or "none")

    legacy_features: Dict[str, float] = {}
    raw_features = signal_ctx.get("features")
    if isinstance(raw_features, Mapping):
        legacy_features = {str(key): float(value) for key, value in raw_features.items() if _finite(value) is not None}
    elif candidate and isinstance(candidate.get("features"), list):
        for index, name in enumerate(FEATURE_NAMES):
            if index < len(candidate["features"]) and candidate["features"][index] is not None:
                legacy_features[name] = float(candidate["features"][index])

    path_ticks = list((candidate or {}).get("path_ticks") or [])

    # Ticks around the trigger/trade.
    lookback = max(int(tick_walk_seconds), int(context_minutes) * 60) + 60
    tick_start = min(trigger_time, entry_time) - lookback
    tick_end = expiry_time + max(float(post_seconds), 60.0)
    ticks, tick_source = _load_ticks(env, run, symbol, tick_start, tick_end)
    signal_entry_price = _finite(trade_context.get("signal_entry_price") or ((trade or {}).get("signal_entry_price")))
    if signal_entry_price is None:
        signal_entry_price = _finite((candidate or {}).get("entry_price")) or entry_price
    signal_timestamp = _finite(trade_context.get("signal_timestamp")) or trigger_time

    # Outcome / expiry price.
    if trade is not None:
        outcome = trade.get("outcome")
        exit_price = _finite(trade.get("exit_price"))
        profit = _finite(trade.get("profit"))
        outcome_source = "broker"
    else:
        hypothetical = _hypothetical_outcome(
            ticks,
            entry_time,
            entry_price,
            side,
            labels=labels,
            candidate_id=(candidate or {}).get("candidate_id"),
        )
        if hypothetical.get("available"):
            exit_price = hypothetical.get("price")
            win = hypothetical.get("win")
            outcome = "win" if win is True else "loss" if win is False else "draw" if win is None else None
        else:
            exit_price = _price_at(ticks, expiry_time)
            delta = (exit_price - entry_price) if exit_price is not None else None
            win = None if delta is None or abs(delta) < 1e-12 else (delta > 0 if side == "CALL" else delta < 0)
            outcome = "win" if win is True else "loss" if win is False else None
        stake_for_profit = float(trade.get("stake") or 1.0) if trade is not None else 1.0
        profit = (payout_rate * stake_for_profit) if outcome == "win" else (-stake_for_profit if outcome == "loss" else 0.0)
        outcome_source = "hypothetical_tick_label"

    during_ticks = [tick for tick in ticks if entry_time <= tick["timestamp"] <= expiry_time]
    during_prices = [float(tick["price"]) for tick in during_ticks]
    if during_prices:
        max_price = max(during_prices)
        min_price = min(during_prices)
        mfe = max(0.0, max_price - entry_price)
        mae = max(0.0, entry_price - min_price)
        ticks_above = sum(1 for price in during_prices if price > entry_price)
        ticks_below = sum(1 for price in during_prices if price < entry_price)
        ticks_at = len(during_prices) - ticks_above - ticks_below
    else:
        max_price = min_price = mfe = mae = None
        ticks_above = ticks_below = ticks_at = 0
    expiry_move = (exit_price - entry_price) if exit_price is not None else None
    expiry_move_pct = (expiry_move / entry_price * 100.0) if expiry_move is not None and entry_price else None

    key_offsets = (-30, -10, -5, 0, 5, 10, 15, 20, 30, 40, 50, 60, 70, 90)
    key_ticks = []
    for offset in key_offsets:
        timestamp = entry_time + offset
        tick = _last_at_or_before(ticks, timestamp)
        if tick is None:
            continue
        key_ticks.append(
            {
                "offset_seconds": offset,
                "timestamp": tick["timestamp"],
                "local": format_local(tick["timestamp"], offset_minutes),
                "utc": format_utc(tick["timestamp"]),
                "price": _round(tick["price"], 4),
                "move_from_entry": _round(float(tick["price"]) - entry_price, 4),
            }
        )
    post_ticks = []
    for offset in (30, 60, 120, 300):
        timestamp = expiry_time + offset
        tick = _last_at_or_before(ticks, timestamp)
        if tick is not None and tick["timestamp"] >= expiry_time:
            post_ticks.append(
                {
                    "offset_seconds": offset,
                    "local": format_local(tick["timestamp"], offset_minutes),
                    "utc": format_utc(tick["timestamp"]),
                    "price": _round(tick["price"], 4),
                }
            )

    # Trend context.
    trigger_price = _finite((candidate or {}).get("entry_price")) or signal_entry_price or entry_price
    trend_changes: Dict[str, Any] = {}
    for minutes in (1, 3, 5, 10, 15):
        timestamp = trigger_time - minutes * 60.0
        start_price = _price_at(ticks, timestamp)
        if start_price is None:
            trend_changes[f"{minutes}m"] = {"available": False}
            continue
        change = float(trigger_price) - float(start_price)
        trend_changes[f"{minutes}m"] = {
            "available": True,
            "minutes": minutes,
            "start_price": _round(start_price, 4),
            "trigger_price": _round(trigger_price, 4),
            "change": _round(change, 4),
            "change_pct": _round(change / start_price * 100.0 if start_price else None, 5),
        }

    bars = _minute_bars(
        ticks,
        math.floor((entry_time - 300.0) / 60.0) * 60.0,
        math.floor((expiry_time + 120.0) / 60.0) * 60.0 + 59.0,
        offset_minutes,
    )
    schedule = _schedule_status(run.get("meta") or {}, trigger_time, offset_minutes)
    local_hour = datetime.fromtimestamp(trigger_time, tz=_zone(offset_minutes)).hour
    utc_hour = datetime.fromtimestamp(trigger_time, tz=timezone.utc).hour

    # Same-trigger and nearby candidate funnel.
    same_trigger: List[dict[str, Any]] = []
    for item in candidates:
        if not _candidate_asset_matches(item, asset_input, symbol):
            continue
        timestamp = _finite(item.get("timestamp"))
        if timestamp is None or abs(timestamp - trigger_time) > 2.0:
            continue
        candidate_id = str(item.get("candidate_id") or "")
        if candidate is not None and candidate_id == candidate.get("candidate_id"):
            continue
        hypo = _hypothetical_outcome(
            ticks,
            timestamp,
            float(item.get("entry_price") or entry_price),
            str(item.get("direction") or ""),
            labels=labels,
            candidate_id=candidate_id,
        )
        same_trigger.append(
            {
                "candidate_id": candidate_id,
                "timestamp": timestamp,
                "local": format_local(timestamp, offset_minutes),
                "utc": format_utc(timestamp),
                "event_id": item.get("event_id"),
                "event_name": EVENT_NAMES.get(int(item.get("event_id") or 0)),
                "reading": item.get("reading"),
                "direction": item.get("direction"),
                "trigger_level": item.get("trigger_level"),
                "entry_price": _round(item.get("entry_price"), 4),
                "directional_probability": _round(item.get("directional_probability")),
                "filter_probability": _round(item.get("filter_probability")),
                "filter_raw_score": _round(item.get("filter_raw_score")),
                "admitted": bool(item.get("admitted")),
                "reason": item.get("reason"),
                "hypothetical_win": hypo.get("win") if hypo.get("available") else None,
                "hypothetical_outcome": (
                    "win" if hypo.get("win") is True else "loss" if hypo.get("win") is False else None
                )
                if hypo.get("available")
                else None,
                "hypothetical_price": hypo.get("price"),
                "hypothetical_delta_price": hypo.get("delta_price"),
            }
        )
    same_trigger.sort(key=lambda item: (item["timestamp"], int(item["event_id"] or 0), item["direction"] or ""))

    nearby_counts: Dict[str, int] = {}
    nearby_list: List[dict[str, Any]] = []
    for item in candidates:
        timestamp = _finite(item.get("timestamp"))
        if timestamp is None:
            continue
        if timestamp < trigger_time - 1.0 or timestamp > expiry_time + 1.0:
            continue
        if candidate is not None and item.get("candidate_id") == candidate.get("candidate_id"):
            continue
        reason = str(item.get("reason") or "unknown")
        nearby_counts[reason] = nearby_counts.get(reason, 0) + 1
        if len(nearby_list) < 12:
            nearby_list.append(
                {
                    "local": format_local(timestamp, offset_minutes),
                    "utc": format_utc(timestamp),
                    "event_id": item.get("event_id"),
                    "direction": item.get("direction"),
                    "reading": item.get("reading"),
                    "trigger_level": item.get("trigger_level"),
                    "admitted": bool(item.get("admitted")),
                    "reason": reason,
                    "filter_probability": _round(item.get("filter_probability")),
                }
            )

    chosen_candidate_dict = None
    if candidate is not None:
        chosen_candidate_dict = {
            "candidate_id": candidate.get("candidate_id"),
            "local": format_local(trigger_time, offset_minutes),
            "utc": format_utc(trigger_time),
            "directional_probability": _round(directional_probability),
            "filter_probability": _round(filter_probability),
            "filter_raw_score": _round(filter_raw),
            "threshold": _round(threshold),
            "admitted": bool(candidate.get("admitted")),
            "reason": candidate.get("reason"),
        }

    model_attr = _model_attribution(
        run,
        symbol,
        candidate,
        signal_ctx,
        directional_probability=directional_probability,
        filter_probability=filter_probability,
    )
    chain_info = _chain_info(
        sequence,
        side=side,
        event_id=event_id,
        trigger_level=trigger_level,
        probability=filter_probability if filter_probability is not None else directional_probability,
        filter_probability=filter_raw if filter_raw is not None else filter_probability,
    )
    during_info = {
        "ticks_during": len(during_ticks),
        "max_price": _round(max_price, 4),
        "min_price": _round(min_price, 4),
        "mfe_points": _round(mfe, 4),
        "mae_points": _round(mae, 4),
        "ticks_above_entry": ticks_above,
        "ticks_below_entry": ticks_below,
        "ticks_at_entry": ticks_at,
        "reading": reading,
    }
    tick_walk = _build_tick_walk(
        ticks,
        trigger_time=trigger_time,
        entry_price=entry_price,
        side=side,
        direction_is_call=(side == "CALL"),
        tick_walk_seconds=int(tick_walk_seconds),
        path_ticks=path_ticks,
        levels=levels,
        during=during_info,
        outcome=outcome,
        same_trigger=same_trigger,
        trend_changes=trend_changes,
        offset_minutes=offset_minutes,
    )

    execution = _execution_audit(
        trade,
        entry_time=entry_time,
        expiry_time=expiry_time,
        entry_price=entry_price,
        exit_price=exit_price,
        signal_entry_price=signal_entry_price,
        signal_timestamp=signal_timestamp,
        levels=levels,
        data_root=env.data_root,
        offset_minutes=offset_minutes,
    )

    counterfactual = None
    if same_trigger:
        opposite = next(
            (
                item
                for item in same_trigger
                if str(item.get("direction") or "").upper() != side
            ),
            None,
        )
        opposite_side = "PUT" if side == "CALL" else "CALL"
        direct = _hypothetical_outcome(
            ticks,
            entry_time,
            entry_price,
            opposite_side,
        )
        counterfactual = {
            "opposite_side": opposite_side,
            "opposite_candidate": opposite,
            "opposite_side_from_ticks": direct if direct.get("available") else None,
            "same_trigger_candidates": same_trigger,
        }

    model_receipt = (
        (candidate or {}).get("model_receipt")
        or signal_ctx.get("model_receipt")
        or ((trade or {}).get("signal_context") or {}).get("model_receipt")
        or (
            ((context_card_raw or {}).get("model_opinion") or {})
            .get("trained", {})
            .get("model_receipt")
            if isinstance((context_card_raw or {}).get("model_opinion"), Mapping)
            and isinstance(
                ((context_card_raw or {}).get("model_opinion") or {}).get("trained"),
                Mapping,
            )
            else None
        )
    )
    package_info = model_attr.get("package") if model_attr.get("package") else {}
    if not package_info:
        run_meta = run.get("meta") or {}
        package = run_meta.get("package") if isinstance(run_meta.get("package"), Mapping) else {}
        package_info = {
            "version": package.get("version") or signal_ctx.get("package_version"),
            "manifest": package.get("manifest"),
            "artifact_path": package.get("artifact_path"),
            "promotion_scope": package.get("promotion_scope"),
        }
    package_info["candidate_policy"] = package_info.get("candidate_policy") or signal_ctx.get("candidate_policy")
    package_info["feature_schema_version"] = package_info.get("feature_schema_version") or signal_ctx.get("feature_schema_version")
    package_info["model_generation"] = (
        package_info.get("model_generation")
        or signal_ctx.get("model_generation")
        or (model_receipt.get("model_generation") if isinstance(model_receipt, Mapping) else None)
    )
    package_info["artifact_schema_version"] = (
        package_info.get("artifact_schema_version")
        or (model_receipt.get("artifact_schema_version") if isinstance(model_receipt, Mapping) else None)
    )

    signal_payload = {
        "event_id": event_id,
        "event_name": event_name,
        "reading": reading,
        "trigger_level": trigger_level,
        "direction": side,
        "setup_type": signal_ctx.get("setup_type") or trade_context.get("setup_type"),
        "trade_type": signal_ctx.get("trade_type") or trade_context.get("trade_type"),
        "signal_timestamp": trigger_time,
        "signal_time_local": format_local(trigger_time, offset_minutes),
        "signal_time_utc": format_utc(trigger_time),
        "signal_price": _round(signal_entry_price, 4),
        "levels": {key: _round(value, 6) for key, value in sorted(levels.items())},
        "engine_mode": engine_mode or None,
        "decision_source": decision_source or None,
        "directional_probability": _round(directional_probability),
        "filter_probability": _round(filter_probability),
        "filter_raw_score": _round(filter_raw),
        "filter_threshold": _round(threshold),
        "manual_probability": _round(manual_probability),
        "manual_score": _round(manual_score),
        "probability_band": decision_summary.get("probability_band"),
        "expected_value": _round(expected_value),
        "payout_rate": _round(payout_rate),
        "admitted": bool(candidate.get("admitted")) if candidate is not None else None,
        "admission_reason": candidate.get("reason") if candidate is not None else None,
        "path_ticks": path_ticks,
        "path_context": (candidate or {}).get("path_context"),
        "features": legacy_features,
        "snapshot_readiness": signal_ctx.get("snapshot_readiness"),
        "model_features": (candidate or {}).get("model_features") if candidate else None,
        "v5_features": (candidate or {}).get("v5_features") if candidate else None,
        "candidate_id": (candidate or {}).get("candidate_id"),
        "candidate_local": format_local(_finite((candidate or {}).get("timestamp")), offset_minutes) if candidate else None,
        "candidate_utc": format_utc(_finite((candidate or {}).get("timestamp"))) if candidate else None,
    }

    verdict = {
        "kind": "trade" if trade is not None else "candidate",
        "mode": run.get("mode"),
        "run_id": run.get("run_id"),
        "trade_id": trade_id,
        "option_id": option_id,
        "candidate_id": (candidate or {}).get("candidate_id"),
        "asset": symbol,
        "side": side,
        "stake": _finite(trade.get("stake")) if trade else None,
        "payout": _finite(trade.get("payout")) if trade else _round(payout_rate),
        "entry_time": entry_time,
        "expiry_time": expiry_time,
        "entry_time_local": format_local(entry_time, offset_minutes),
        "entry_time_utc": format_utc(entry_time),
        "expiry_time_local": format_local(expiry_time, offset_minutes),
        "expiry_time_utc": format_utc(expiry_time),
        "entry_price": _round(entry_price, 4),
        "exit_price": _round(exit_price, 4),
        "expiry_move_points": _round(expiry_move, 4),
        "expiry_move_pct": _round(expiry_move_pct, 5),
        "outcome": outcome,
        "outcome_source": outcome_source,
        "profit": _round(profit, 4),
        "hypothetical": trade is None,
        "expiry_tick_price": _round((_last_at_or_before(ticks, expiry_time) or {}).get("price"), 4)
        if _last_at_or_before(ticks, expiry_time)
        else None,
        "settlement_tick_price": _round((_first_at_or_after(ticks, expiry_time) or {}).get("price"), 4)
        if _first_at_or_after(ticks, expiry_time)
        else None,
    }

    source_files = {
        "run_dir": str(run["dir"]),
        "trades": str(Path(run["dir"]) / "trades.jsonl"),
        "signals": str(Path(run["dir"]) / "signals.jsonl"),
        "ticks": str(Path(run["dir"]) / "ticks.jsonl") if (Path(run["dir"]) / "ticks.jsonl").is_file() else None,
        "ticks_source": tick_source,
        "candidate_ledger": str(
            (_files_for_asset(_ledger_path(env, run), "candidates.jsonl", asset_input) or [_ledger_path(env, run) / "candidates.jsonl"])[0]
        ),
        "labels": str(
            (_files_for_asset(_ledger_path(env, run), "labels.jsonl", asset_input) or [_ledger_path(env, run) / "labels.jsonl"])[0]
        ),
        "decision_journal": str(decision_path) if decision_path.is_file() else None,
        "decision_labels": (
            str(decision_path.parent / "labels.jsonl")
            if (decision_path.parent / "labels.jsonl").is_file()
            else None
        ),
        "package_metadata": (
            str(Path(str(package_info.get("artifact_path"))) / "metadata.json")
            if package_info.get("artifact_path")
            else None
        ),
    }

    explanation = []
    if engine_mode == "manual":
        action_text = decision_summary.get("action") or "skip"
        explanation.append(
            f"Manual engine decision: action={action_text}, "
            f"primary reason={decision_summary.get('primary_reason') or 'n/a'}, "
            f"score={decision_summary.get('manual_score')}, "
            f"profile={decision_summary.get('profile_id') or 'n/a'}, "
            f"probability band={decision_summary.get('probability_band') or 'unknown'}."
        )
        if decision_summary.get("playbook_id"):
            explanation.append(
                f"Playbook family {decision_summary.get('playbook_id')} "
                f"({decision_summary.get('playbook_status')}) returned "
                f"{decision_summary.get('playbook_decision')}."
            )
        if decision_summary.get("condition_key"):
            explanation.append(
                f"Condition risk key {decision_summary.get('condition_key')} "
                f"action={decision_summary.get('condition_action')}."
            )
    else:
        if directional_probability is not None:
            explanation.append(
                f"The model scored this as a {directional_probability * 100:.1f}% {side} "
                f"{reading or ''} setup at event {event_id}"
                + (f" ({event_name})" if event_name else "")
                + (f", trigger {trigger_level}" if trigger_level else "")
                + "."
            )
        if filter_probability is not None:
            threshold_text = f" against a {threshold:.2f} threshold" if threshold is not None else ""
            explanation.append(
                f"The filter probability was {filter_probability * 100:.2f}%{threshold_text}."
            )
        if isinstance(model_receipt, Mapping) and model_receipt:
            explanation.append(
                f"Model receipt: {model_receipt.get('model_id') or model_receipt.get('version')} "
                f"(schema {model_receipt.get('feature_schema_version')}, "
                f"threshold {model_receipt.get('threshold')})."
            )
    trend_5m = trend_changes.get("5m") or {}
    if trend_5m.get("available"):
        explanation.append(
            f"The 5m pre-trigger move was {trend_5m['change']:+.2f} points."
        )
    directional_attr = model_attr.get("directional") if isinstance(model_attr, dict) else None
    if directional_attr and directional_attr.get("top_positive"):
        top = directional_attr["top_positive"][:3]
        explanation.append(
            "Top positive directional drivers: "
            + ", ".join(
                f"{_friendly_feature(term['feature'])} ({term['contribution']:+.3f})"
                for term in top
            )
            + "."
        )
    if directional_attr and directional_attr.get("top_negative"):
        top = directional_attr["top_negative"][:3]
        explanation.append(
            "Top negative directional drivers: "
            + ", ".join(
                f"{_friendly_feature(term['feature'])} ({term['contribution']:+.3f})"
                for term in top
            )
            + "."
        )

    analogs = (
        _historical_analogs(
            env,
            symbol,
            event_id=event_id,
            reading=reading,
            side=side,
            trigger_level=trigger_level,
            probability=filter_probability if filter_probability is not None else directional_probability,
            chain=chain,
        )
        if compare
        else {"available": False, "reason": "not requested (use --compare)"}
    )

    result: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": format_utc(datetime.now(tz=timezone.utc).timestamp()),
        "query": {
            "asset_input": asset_input,
            "asset": symbol,
            "time_input": time_text,
            "requested_time": requested_epoch,
            "requested_time_local": format_local(requested_epoch, offset_minutes),
            "requested_time_utc": format_utc(requested_epoch),
            "timezone": zone_label(offset_minutes),
            "timezone_offset_minutes": int(offset_minutes),
            "mode_requested": "candidate" if candidate_only else "trade",
            "window_seconds": float(window),
        },
        "resolution": {
            "kind": "candidate" if candidate_only else ("trade" if trade is not None else "candidate"),
            "run_id": run.get("run_id"),
            "mode": run.get("mode"),
            "trade_id": trade_id,
            "option_id": option_id,
            "candidate_id": (candidate or {}).get("candidate_id"),
            "alternatives": [
                {
                    "trade_id": item.get("trade_id"),
                    "option_id": item.get("broker_option_id"),
                    "run_id": item.get("run_id"),
                    "mode": (item.get("_run") or {}).get("mode"),
                    "entry_time_local": format_local(_finite(item.get("entry_time")), offset_minutes),
                    "entry_time_utc": format_utc(_finite(item.get("entry_time"))),
                }
                for item in alternatives
            ],
        },
        "verdict": verdict,
        "engine": {
            "mode": engine_mode or None,
            "decision_source": decision_source or None,
            "signal_set": (
                ((run.get("meta") or {}).get("settings") or {}).get("signal_set_name")
                if isinstance((run.get("meta") or {}).get("settings"), Mapping)
                else None
            ),
        },
        "tick_walk": tick_walk,
        "context_card": context_card_raw,
        "playbook_decision": (
            (candidate or {}).get("playbook_decision")
            or ((candidate or {}).get("context_card") or {}).get("playbook_decision")
            or ((trade or {}).get("signal_context") or {}).get("playbook_decision")
            or (decision_summary.get("playbook") if isinstance(decision_summary.get("playbook"), Mapping) else None)
        ),
        "risk_decision": (
            ((trade or {}).get("signal_context") or {}).get("risk_decision")
            or signal_ctx.get("risk_decision")
        ),
        "manual_decision": decision_summary or (
            (candidate or {}).get("manual_decision")
            or ((trade or {}).get("signal_context") or {}).get("manual_decision")
            or signal_ctx.get("manual_decision")
        ),
        "decision_journal": decision_summary or None,
        "model_receipt": model_receipt,
        "signal": signal_payload,
        "model": {
            "package": package_info,
            "attribution": model_attr,
            "explanation": explanation,
        },
        "chain": chain_info,
        "execution": execution,
        "price": {
            **during_info,
            "expiry_move_points": _round(expiry_move, 4),
            "expiry_move_pct": _round(expiry_move_pct, 5),
            "key_ticks": key_ticks,
            "post_expiry_ticks": post_ticks,
        },
        "context": {
            "trends": trend_changes,
            "bars_1m": bars,
            "session": {
                "local_hour": local_hour,
                "utc_hour": utc_hour,
                "hour_bucket_utc": _session_bucket(trigger_time),
                "session_bucket_utc": _session_bucket(trigger_time),
                "schedule": schedule,
            },
        },
        "candidates": {
            "same_trigger": same_trigger,
            "nearby_reason_counts": nearby_counts,
            "nearby": nearby_list,
            "counterfactual": counterfactual,
        },
        "analogs": analogs,
        "sources": source_files,
        "caveats": [
            "A single trade is one sample; a model probability is a distribution, not certainty.",
            "Candidate-only outcomes are hypothetical tick labels, not broker settlements.",
            "In-sample, synthetic, holdout, and live statistics are labeled separately; do not mix them.",
        ],
    }
    return _json_safe(result)


def reconstruct(
    env: ResearchEnvironment,
    asset_input: str,
    time_text: str,
    *,
    candidate_only: bool = False,
    window: float = DEFAULT_WINDOW_SECONDS,
    tick_walk_seconds: int = DEFAULT_TICK_WALK_SECONDS,
    context_minutes: int = DEFAULT_CONTEXT_MINUTES,
    post_seconds: int = DEFAULT_POST_SECONDS,
    tz_offset_minutes: Optional[int] = None,
    use_utc: bool = False,
    mode: Optional[str] = None,
    run_id: Optional[str] = None,
    trade_id: Optional[str] = None,
    compare: bool = False,
) -> dict[str, Any]:
    runs = discover_runs(env, asset_input, mode=mode, run_id=run_id)
    if trade_id:
        runs = [run for run in runs if any(t.get("trade_id") == trade_id for t in _merge_trades(run))]
    if not runs:
        scope = f"mode={mode}" if mode else "all modes"
        raise ReconstructionError(
            f"no runs found for asset {asset_input!r} ({scope}) under {env.run_root}"
        )
    symbol = env.symbol_hint or str(runs[0].get("symbol") or asset_input)
    # If the settings hint was absent, prefer the symbol recorded in a run that
    # actually contains trades for this asset.
    offset_minutes = env.offset_minutes_hint
    if offset_minutes is None:
        offset_minutes = next((run.get("offset_minutes") for run in runs if run.get("offset_minutes") is not None), None)
    if offset_minutes is None:
        offset_minutes = 0 if use_utc else int(datetime.now().astimezone().utcoffset().total_seconds() // 60)
    if tz_offset_minutes is not None:
        offset_minutes = int(round(float(tz_offset_minutes) * 60))
    elif use_utc:
        offset_minutes = 0

    # Resolve a time-only query against the latest matching local date.
    parsed_epoch, time_only = parse_requested_time(time_text, offset_minutes)
    if time_only is not None:
        hour, minute, seconds = time_only
        requested_tod = hour * 3600 + minute * 60 + seconds
        dates = _available_dates(
            env,
            runs,
            asset_input,
            offset_minutes,
            requested_tod,
            window,
            include_candidates=candidate_only,
        )
        anchor = dates[0] if dates else datetime.now(tz=_zone(offset_minutes)).strftime("%Y-%m-%d")
        parsed_epoch, _ = parse_requested_time(time_text, offset_minutes, anchor_date=anchor)
    requested_epoch = parsed_epoch

    # Locate a trade (used to disambiguate a candidate and to qualify the card).
    all_trades: List[dict[str, Any]] = []
    for run in runs:
        for trade_item in _merge_trades(run):
            trade_item["_run"] = run
            all_trades.append(trade_item)
    trade_hits: List[Tuple[float, dict[str, Any]]] = []
    for item in all_trades:
        if trade_id and item.get("trade_id") != trade_id:
            continue
        timestamps = _trade_timestamps(item)
        if not timestamps:
            continue
        distance = min(abs(timestamp - requested_epoch) for timestamp in timestamps)
        if distance <= window:
            trade_hits.append((distance, item))
    trade_hits.sort(key=lambda pair: (pair[0], pair[1].get("entry_time") or 0.0))
    matched_trade: Optional[dict[str, Any]] = trade_hits[0][1] if trade_hits else None
    trade_alternatives = [item for _, item in trade_hits[1:6]]

    matched_candidate: Optional[Mapping[str, Any]] = None
    candidate_alternatives: List[Mapping[str, Any]] = []
    if candidate_only:
        candidate_hits: List[Mapping[str, Any]] = []
        for run in runs:
            candidates, _labels = _load_ledger(env, run, asset_input)
            for item in candidates:
                if not _candidate_asset_matches(item, asset_input, symbol):
                    continue
                row = dict(item)
                row["_run"] = run
                candidate_hits.append(row)
        nearest, alternatives = _pick_nearest_candidate(
            candidate_hits, requested_epoch, window, asset_input, symbol
        )
        if nearest is None:
            raise ReconstructionError(
                f"no candidate found for {asset_input!r} within ±{window:g}s of {time_text!r} "
                f"in {len(runs)} matching run(s)"
            )
        matched_candidate = dict(nearest)
        matched_candidate["_run"] = next(
            (
                item["_run"]
                for item in candidate_hits
                if item.get("candidate_id") == matched_candidate.get("candidate_id")
            ),
            matched_candidate.get("_run"),
        )
        # If a trade exists at the exact same trigger, prefer the candidate row
        # that belongs to that trade (for duplicate event ids at one tick).
        if matched_trade is not None:
            trade_trigger = _finite(
                ((matched_trade.get("signal_context") or {}).get("signal_timestamp"))
                if isinstance(matched_trade.get("signal_context"), Mapping)
                else None
            ) or _finite(matched_trade.get("entry_time"))
            if trade_trigger is not None and abs(trade_trigger - matched_candidate["timestamp"]) <= 2.0:
                trade_candidate = _pick_candidate_for_trade(candidate_hits, matched_trade)
                if trade_candidate is not None:
                    matched_candidate = dict(trade_candidate)
                    matched_candidate["_run"] = next(
                        (
                            item["_run"]
                            for item in candidate_hits
                            if item.get("candidate_id") == matched_candidate.get("candidate_id")
                        ),
                        matched_candidate.get("_run"),
                    )
        candidate_alternatives = [
            item
            for item in alternatives
            if item.get("candidate_id") != matched_candidate.get("candidate_id")
        ][:5]
        # Candidate mode only links the broker trade when it belongs to this
        # exact candidate trigger. A trade whose expiry merely falls in the
        # lookup window must not hijack a different candidate.
        trade_trigger = None
        if matched_trade is not None:
            trade_trigger = _finite(
                ((matched_trade.get("signal_context") or {}).get("signal_timestamp"))
                if isinstance(matched_trade.get("signal_context"), Mapping)
                else None
            ) or _finite(matched_trade.get("entry_time"))
        if (
            matched_trade is not None
            and trade_trigger is not None
            and abs(trade_trigger - float(matched_candidate["timestamp"])) <= 2.0
            and _candidate_matches_trade(
                matched_candidate,
                matched_trade,
                trigger_timestamp=trade_trigger,
            )
        ):
            chosen_trade = matched_trade
        else:
            chosen_trade = None
    else:
        if matched_trade is None:
            raise ReconstructionError(
                f"no trade found for {asset_input!r} within ±{window:g}s of {time_text!r}; "
                "use --candidate to inspect a non-traded signal"
            )
        # Find the candidate corresponding to the trade.
        run = matched_trade["_run"]
        candidates, _labels = _load_ledger(env, run, asset_input)
        selected = _pick_candidate_for_trade(candidates, matched_trade)
        if selected is not None:
            matched_candidate = dict(selected)
            matched_candidate["_run"] = run
        chosen_trade = matched_trade

    if candidate_only and matched_candidate is not None:
        chosen_run = matched_candidate.get("_run")
        if chosen_run is None:
            # Attach the run that owns the candidate ledger row.
            for run in runs:
                candidates, _ = _load_ledger(env, run, asset_input)
                if any(item.get("candidate_id") == matched_candidate.get("candidate_id") for item in candidates):
                    chosen_run = run
                    break
        if chosen_run is None:
            raise ReconstructionError("could not resolve the run for the candidate")
        matched_candidate["_run"] = chosen_run
    result = _build_result(
        env=env,
        runs=runs,
        asset_input=asset_input,
        time_text=time_text,
        requested_epoch=requested_epoch,
        offset_minutes=offset_minutes,
        symbol=symbol,
        candidate_only=candidate_only,
        trade=chosen_trade,
        candidate=matched_candidate,
        alternatives=trade_alternatives if not candidate_only else candidate_alternatives,
        window=window,
        tick_walk_seconds=tick_walk_seconds,
        context_minutes=context_minutes,
        post_seconds=post_seconds,
        compare=compare,
    )
    return result


def _fmt_num(value: Any, digits: int = 2, *, signed: bool = False) -> str:
    number = _finite(value)
    if number is None:
        return "n/a"
    if signed:
        return f"{number:+.{digits}f}"
    return f"{number:.{digits}f}"


def _fmt_pct(value: Any, digits: int = 2) -> str:
    number = _finite(value)
    if number is None:
        return "n/a"
    return f"{number * 100:.{digits}f}%"


def _fmt_money(value: Any, digits: int = 2) -> str:
    number = _finite(value)
    if number is None:
        return "n/a"
    return f"${number:+.{digits}f}" if abs(number) > 1e-9 else "$0.00"


def _term_terms(terms: Sequence[Mapping[str, Any]], limit: int = 4) -> str:
    parts = []
    for term in list(terms)[:limit]:
        parts.append(
            f"{_friendly_feature(str(term.get('feature')))} "
            f"{_fmt_num(term.get('value'), 3, signed=True)} ({_fmt_num(term.get('contribution'), 3, signed=True)})"
        )
    return "; ".join(parts) if parts else "n/a"


def render_text(result: Mapping[str, Any]) -> str:
    lines: List[str] = []
    w = lines.append
    query = result.get("query") or {}
    resolution = result.get("resolution") or {}
    verdict = result.get("verdict") or {}
    signal = result.get("signal") or {}
    engine = result.get("engine") or {}
    model = result.get("model") or {}
    attribution = model.get("attribution") or {}
    chain = result.get("chain") or {}
    execution = result.get("execution") or {}
    price = result.get("price") or {}
    tick_walk = result.get("tick_walk") or {}
    context = result.get("context") or {}
    candidates = result.get("candidates") or {}
    analogs = result.get("analogs") or {}
    risk_decision = result.get("risk_decision") or {}
    manual_decision = (
        result.get("decision_journal") or result.get("manual_decision") or {}
    )

    w("=" * 78)
    w(f"TRADE AUTOPSY  {query.get('asset')}  @  {query.get('requested_time_local')} ({query.get('timezone')})")
    w(f"UTC            {query.get('requested_time_utc')}")
    w(f"Resolved       {resolution.get('kind')} / mode={resolution.get('mode')} / run={resolution.get('run_id')}")
    w(
        f"Engine         mode={engine.get('mode') or signal.get('engine_mode') or 'n/a'} "
        f"decision_source={engine.get('decision_source') or signal.get('decision_source') or 'n/a'} "
        f"signal_set={engine.get('signal_set') or 'n/a'}"
    )
    if verdict.get("trade_id"):
        w(f"Trade          {verdict.get('trade_id')}  option={verdict.get('option_id')}")
    if verdict.get("candidate_id"):
        w(f"Candidate      {verdict.get('candidate_id')}  (candidate-only={verdict.get('hypothetical')})")
    w("=" * 78)

    w("")
    w("VERDICT")
    stake = _finite(verdict.get("stake"))
    stake_text = f"${stake:.2f}" if stake is not None else "n/a"
    w(f"  Side / stake / payout : {verdict.get('side')} / {stake_text} / {verdict.get('payout')}")
    w(f"  Open                  : {verdict.get('entry_time_local')}  (UTC {verdict.get('entry_time_utc')})")
    w(f"  Expiry                : {verdict.get('expiry_time_local')}  (UTC {verdict.get('expiry_time_utc')})")
    w(f"  Entry -> expiry       : {_fmt_num(verdict.get('entry_price'), 2)} -> {_fmt_num(verdict.get('exit_price'), 2)}  ({_fmt_num(verdict.get('expiry_move_points'), 2, signed=True)} pts)")
    w(f"  Outcome               : {str(verdict.get('outcome') or 'unresolved').upper()}  profit {_fmt_money(verdict.get('profit'))}  [{verdict.get('outcome_source')}]")
    engine_mode = str(
        engine.get("mode") or signal.get("engine_mode") or manual_decision.get("engine_mode") or ""
    ).lower()
    if engine_mode == "manual":
        w(
            f"  Manual probability    : {_fmt_pct(signal.get('manual_probability'))} "
            f"band={signal.get('probability_band') or manual_decision.get('probability_band')} "
            f"score={_fmt_num(signal.get('manual_score'), 4, signed=False)}"
        )
    else:
        w(f"  Model confidence      : directional {_fmt_pct(signal.get('directional_probability'))} / filter {_fmt_pct(signal.get('filter_probability'))} (threshold {_fmt_pct(signal.get('filter_threshold'))})")
    w(f"  Expected value        : {_fmt_num(signal.get('expected_value'), 4, signed=True)} at payout {signal.get('payout_rate')}")

    w("")
    w(f"TICK WALK — {tick_walk.get('window_seconds')}s BEFORE TRIGGER")
    w("  " + str(tick_walk.get("summary") or "No tick walk available."))

    context_card = result.get("context_card")
    if isinstance(context_card, Mapping):
        w("")
        w("CONTEXT CARD")
        for line in render_context_card_markdown(context_card).splitlines():
            w("  " + line.replace("**", ""))
    if isinstance(risk_decision, Mapping) and risk_decision:
        w("")
        w("RISK ENGINE DECISION")
        w(
            f"  mode={risk_decision.get('stake_mode')} base={_fmt_money(risk_decision.get('base_stake'))} "
            f"stake={_fmt_money(risk_decision.get('stake'))} multiplier={risk_decision.get('multiplier')} "
            f"level={risk_decision.get('level')} reason={risk_decision.get('reason')}"
        )
        w(
            f"  probability={_fmt_pct(risk_decision.get('probability_used'))} "
            f"source={risk_decision.get('probability_source')} band={risk_decision.get('probability_band')} "
            f"band_cap={risk_decision.get('band_cap')} conviction={risk_decision.get('conviction')} "
            f"cap_applied={risk_decision.get('cap_applied')}"
        )

    if isinstance(manual_decision, Mapping) and manual_decision:
        w("")
        w("DECISION JOURNAL")
        w(
            f"  decision_id={manual_decision.get('decision_id')} "
            f"action={manual_decision.get('action')} "
            f"primary_reason={manual_decision.get('primary_reason')} "
            f"reason_codes={manual_decision.get('reason_codes')}"
        )
        w(
            f"  workflow={manual_decision.get('workflow')} "
            f"execution_policy={manual_decision.get('execution_policy')} "
            f"engine_mode={manual_decision.get('engine_mode')} "
            f"decision_source={manual_decision.get('decision_source')}"
        )
        w(
            f"  score={manual_decision.get('manual_score')} "
            f"probability={_fmt_pct(manual_decision.get('manual_probability'))} "
            f"band={manual_decision.get('probability_band')} "
            f"candidate_rank={manual_decision.get('candidate_rank')} "
            f"clear_winner={manual_decision.get('clear_winner')} "
            f"signal_conflict={manual_decision.get('signal_conflict')}"
        )
        if manual_decision.get("profile_id"):
            w(
                f"  profile={manual_decision.get('profile_id')} "
                f"profile_meta={manual_decision.get('profile')}"
            )
        if manual_decision.get("condition_key") or manual_decision.get("condition"):
            w(
                f"  condition_key={manual_decision.get('condition_key')} "
                f"condition_action={manual_decision.get('condition_action')} "
                f"condition={manual_decision.get('condition')}"
            )
        if manual_decision.get("playbook_id") or manual_decision.get("playbook"):
            w(
                f"  playbook={manual_decision.get('playbook_id')} "
                f"status={manual_decision.get('playbook_status')} "
                f"decision={manual_decision.get('playbook_decision')} "
                f"band={manual_decision.get('probability_band')} "
                f"playbook_probability={_fmt_pct(manual_decision.get('playbook_probability'))}"
            )
        if manual_decision.get("_label") or manual_decision.get("outcome") is not None:
            w(f"  journal_label={manual_decision.get('_label') or manual_decision.get('outcome')}")
    model_receipt = result.get("model_receipt") or {}
    if isinstance(model_receipt, Mapping) and model_receipt:
        w("")
        w("MODEL RECEIPT (GENERIC)")
        for key, value in sorted(model_receipt.items()):
            if isinstance(value, (str, int, float, bool)) or value is None:
                w(f"  {key}: {value}")
            else:
                w(f"  {key}: {json.dumps(value, sort_keys=True, default=str)}")

    w("")
    w("SIGNAL & MODEL RECEIPT")
    w(f"  Event                 : {signal.get('event_id')} ({signal.get('event_name')}) / {signal.get('reading')} / trigger {signal.get('trigger_level')}")
    w(f"  Direction / setup     : {signal.get('direction')} / {signal.get('setup_type')}")
    w(f"  Signal time           : {signal.get('signal_time_local')}  (UTC {signal.get('signal_time_utc')})  price {_fmt_num(signal.get('signal_price'), 2)}")
    levels = signal.get("levels") or {}
    if levels:
        w(f"  Levels                : ATR7={_fmt_num(levels.get('atr_7'), 4)}, high3={_fmt_num(levels.get('high_3'), 2)}, low3={_fmt_num(levels.get('low_3'), 2)}, POC3={_fmt_num(levels.get('poc_3'), 2)}, VAH3={_fmt_num(levels.get('vah_3'), 2)}, VAL3={_fmt_num(levels.get('val_3'), 2)}")
    w(f"  Admission             : admitted={signal.get('admitted')} reason={signal.get('admission_reason')}")
    if chain.get("available"):
        w(f"  Chain                 : {chain.get('chain')} losses={chain.get('consecutive_losses')} last={chain.get('last_outcome')} event={chain.get('last_event_id')} side={chain.get('last_side')} trigger={chain.get('last_trigger_level')}")
        w(f"                          {chain.get('admission_note')}")
    pkg = model.get("package") or {}
    if pkg:
        w(
            f"  Package               : {pkg.get('version')} ({pkg.get('promotion_scope')}) "
            f"generation={pkg.get('model_generation') or 'n/a'} "
            f"schema={pkg.get('artifact_schema_version')} "
            f"feature_schema={pkg.get('feature_schema_version') or 'n/a'} "
            f"manifest={pkg.get('manifest')}"
        )
    if attribution.get("available"):
        directional_attr = attribution.get("directional") or {}
        filter_attr = attribution.get("filter") or {}
        if directional_attr.get("available"):
            w(f"  Directional intercept : {_fmt_num(directional_attr.get('intercept'), 4)}  logit={_fmt_num(directional_attr.get('logit'), 4)}  reconstructed p={_fmt_pct(directional_attr.get('reconstructed_probability'))}")
            w(f"  Positive drivers      : {_term_terms(directional_attr.get('top_positive') or [])}")
            w(f"  Negative drivers      : {_term_terms(directional_attr.get('top_negative') or [])}")
        if filter_attr.get("available"):
            w(f"  Filter attribution    : intercept={_fmt_num(filter_attr.get('intercept'), 4)}  logit={_fmt_num(filter_attr.get('logit'), 4)}  reconstructed p={_fmt_pct(filter_attr.get('reconstructed_probability'))}")
            w(f"    top positive        : {_term_terms(filter_attr.get('top_positive') or [], 3)}")
            w(f"    top negative        : {_term_terms(filter_attr.get('top_negative') or [], 3)}")
    else:
        w(f"  Attribution           : unavailable ({attribution.get('reason')})")
    for sentence in model.get("explanation") or []:
        w(f"  - {sentence}")

    w("")
    w("EXECUTION AUDIT")
    if not execution.get("available"):
        w(f"  Candidate-only: {execution.get('note')}")
        w(f"  Hypothetical expiry   : {execution.get('hypothetical_expiry_time_local')} (UTC {execution.get('hypothetical_expiry_time_utc')})")
    else:
        w(f"  Request / option      : {execution.get('request_id')} / {execution.get('option_id')}  balance={execution.get('balance_id')}")
        w(f"  Broker created/expiry : {execution.get('broker_created_local')} / {execution.get('broker_expiry_local')}")
        w(f"  Fill vs signal        : {_fmt_num(execution.get('fill_slippage_points'), 4, signed=True)} points (signal->fill {_fmt_num(execution.get('signal_to_fill_seconds'), 3, signed=True)}s)")
        w(f"  Settlement            : {execution.get('settlement_time_local')} source={execution.get('settlement_source')} late={_fmt_num(execution.get('late_seconds'), 3)}")
        w("  Checks:")
        for check in execution.get("checks") or []:
            w(f"    [{str(check.get('status')).upper():4s}] {check.get('check')}: {check.get('detail')}")
        if execution.get("journal_events"):
            w(f"  Journal entries       : {len(execution.get('journal_events') or [])}")
        w(f"  Anomalies             : {', '.join(execution.get('anomalies') or []) or 'none'}")

    w("")
    w("PRICE RECONSTRUCTION")
    w(f"  During contract       : {price.get('ticks_during')} ticks; max favorable {_fmt_num(price.get('mfe_points'), 2, signed=True)}, max adverse {_fmt_num(price.get('mae_points'), 2, signed=True)}")
    w(f"  Ticks above/below     : {price.get('ticks_above_entry')} above / {price.get('ticks_below_entry')} below / {price.get('ticks_at_entry')} at entry")
    w("  Key ticks (local time, price):")
    for tick in price.get("key_ticks") or []:
        w(f"    T{tick.get('offset_seconds'):+4d}s  {tick.get('local')}  {_fmt_num(tick.get('price'), 2)}  ({_fmt_num(tick.get('move_from_entry'), 2, signed=True)})")
    if price.get("post_expiry_ticks"):
        w("  Post-expiry follow-through:")
        for tick in price.get("post_expiry_ticks") or []:
            w(f"    +{tick.get('offset_seconds')}s  {tick.get('local')}  {_fmt_num(tick.get('price'), 2)}")

    w("")
    w("MARKET CONTEXT")
    for label, item in (context.get("trends") or {}).items():
        if item.get("available"):
            w(f"  {label:>3s} before trigger : {_fmt_num(item.get('change'), 2, signed=True)} pts  ({_fmt_num(item.get('start_price'), 2)} -> {_fmt_num(item.get('trigger_price'), 2)})")
        else:
            w(f"  {label:>3s} before trigger : n/a")
    session = context.get("session") or {}
    schedule = session.get("schedule") or {}
    w(f"  Session               : local hour {session.get('local_hour')}, UTC hour {session.get('utc_hour')}, bucket {session.get('session_bucket_utc')}")
    if schedule.get("available"):
        w(f"  Schedule              : open={schedule.get('is_open')} entry_allowed={schedule.get('entry_allowed')} remaining={schedule.get('seconds_to_close')}s")
    bars = context.get("bars_1m") or []
    if bars:
        w("  1m bars (local time | O H L C | range | ticks):")
        for bar in bars:
            w(f"    {bar.get('local')} | {_fmt_num(bar.get('open'), 2)} {_fmt_num(bar.get('high'), 2)} {_fmt_num(bar.get('low'), 2)} {_fmt_num(bar.get('close'), 2)} | {_fmt_num(bar.get('range'), 2)} | {bar.get('ticks')}")

    w("")
    w("CANDIDATES & FUNNEL")
    same = candidates.get("same_trigger") or []
    if same:
        for item in same:
            outcome_text = item.get("hypothetical_outcome") or "n/a"
            w(f"  Same tick: ev{item.get('event_id')} {item.get('direction')} {item.get('reading')} {item.get('trigger_level')} "
              f"pdir={_fmt_num(item.get('directional_probability'), 4)} filter={_fmt_num(item.get('filter_probability'), 4)} "
              f"admitted={item.get('admitted')} reason={item.get('reason')} -> imaginary {outcome_text}")
    else:
        w("  Same tick candidates  : none recorded")
    counts = candidates.get("nearby_reason_counts") or {}
    if counts:
        w(f"  During/near trade     : {counts}")
    cf = candidates.get("counterfactual") or {}
    opposite = cf.get("opposite_side_from_ticks")
    if opposite:
        w(f"  Opposite side ({cf.get('opposite_side')}) : {opposite.get('delta_price')} pts -> hypothetical {'WIN' if opposite.get('win') else 'LOSS'} (ticks)")

    w("")
    w("HISTORICAL ANALOGS")
    if analogs.get("available"):
        for match in analogs.get("matches") or []:
            setup = match.get("same_setup") or {}
            bucket = match.get("probability_bucket") or {}
            w(f"  {match.get('name')} [{match.get('kind')}] chain={match.get('chain')}")
            w(f"    same setup: n={setup.get('trades')} win={_fmt_pct(setup.get('win_rate'))} pnl@1={_fmt_money(setup.get('pnl_stake1'))} CI={setup.get('ci95')}")
            w(f"    prob {bucket.get('low')}-{bucket.get('high')}: n={bucket.get('trades')} win={_fmt_pct(bucket.get('win_rate'))} pnl@1={_fmt_money(bucket.get('pnl_stake1'))}")
    else:
        w(f"  {analogs.get('reason') or 'not available'}")

    w("")
    w("EVIDENCE")
    for key, value in (result.get("sources") or {}).items():
        if value:
            w(f"  {key}: {value}")
    w("")
    w("Caveats: " + " ".join(result.get("caveats") or []))
    return "\n".join(lines)


def render_markdown(result: Mapping[str, Any]) -> str:
    query = result.get("query") or {}
    resolution = result.get("resolution") or {}
    verdict = result.get("verdict") or {}
    signal = result.get("signal") or {}
    engine = result.get("engine") or {}
    model = result.get("model") or {}
    attribution = model.get("attribution") or {}
    chain = result.get("chain") or {}
    execution = result.get("execution") or {}
    price = result.get("price") or {}
    tick_walk = result.get("tick_walk") or {}
    context = result.get("context") or {}
    candidates = result.get("candidates") or {}
    analogs = result.get("analogs") or {}
    risk_decision = result.get("risk_decision") or {}
    decision_journal = (
        result.get("decision_journal") or result.get("manual_decision") or {}
    )
    lines: List[str] = []
    w = lines.append
    w(f"# Trade Autopsy — {query.get('asset')} @ {query.get('requested_time_local')} ({query.get('timezone')})")
    w("")
    w(f"- UTC query time: `{query.get('requested_time_utc')}` (window ±{query.get('window_seconds')}s)")
    w(f"- Resolved: **{resolution.get('kind')}** · mode `{resolution.get('mode')}` · run `{resolution.get('run_id')}`")
    w(
        f"- Engine: mode `{engine.get('mode') or signal.get('engine_mode') or 'n/a'}` · "
        f"decision source `{engine.get('decision_source') or signal.get('decision_source') or 'n/a'}` · "
        f"signal set `{engine.get('signal_set') or 'n/a'}`"
    )
    if verdict.get("trade_id"):
        w(f"- Trade: `{verdict.get('trade_id')}` · option `{verdict.get('option_id')}`")
    if verdict.get("candidate_id"):
        w(f"- Candidate: `{verdict.get('candidate_id')}` · hypothetical={verdict.get('hypothetical')}")
    w("")
    w("## Verdict")
    w("")
    w("| Field | Value |")
    w("|---|---|")
    stake = _finite(verdict.get("stake"))
    stake_text = f"${stake:.2f}" if stake is not None else "n/a"
    w(f"| Side / stake / payout | {verdict.get('side')} / {stake_text} / {verdict.get('payout')} |")
    w(f"| Open | {verdict.get('entry_time_local')} ({verdict.get('entry_time_utc')}) |")
    w(f"| Expiry | {verdict.get('expiry_time_local')} ({verdict.get('expiry_time_utc')}) |")
    w(f"| Entry → expiry | {_fmt_num(verdict.get('entry_price'), 2)} → {_fmt_num(verdict.get('exit_price'), 2)} ({_fmt_num(verdict.get('expiry_move_points'), 2, signed=True)} pts) |")
    w(f"| Outcome | **{str(verdict.get('outcome') or 'unresolved').upper()}** · profit {_fmt_money(verdict.get('profit'))} · source `{verdict.get('outcome_source')}` |")
    engine_mode = str(
        engine.get("mode") or signal.get("engine_mode") or decision_journal.get("engine_mode") or ""
    ).lower()
    if engine_mode == "manual":
        w(
            f"| Manual probability | {_fmt_pct(signal.get('manual_probability'))} "
            f"(band `{signal.get('probability_band') or decision_journal.get('probability_band')}`, "
            f"score {_fmt_num(signal.get('manual_score'), 4)}) |"
        )
    else:
        w(f"| Directional probability | {_fmt_pct(signal.get('directional_probability'))} |")
        w(f"| Filter probability / threshold | {_fmt_pct(signal.get('filter_probability'))} / {_fmt_pct(signal.get('filter_threshold'))} |")
    w(f"| Expected value | {_fmt_num(signal.get('expected_value'), 4, signed=True)} at payout {signal.get('payout_rate')} |")
    w("")
    w(f"## Tick walk — past {tick_walk.get('window_seconds')}s")
    w("")
    w(str(tick_walk.get("summary") or "No tick walk available."))
    w("")
    if tick_walk.get("samples"):
        w("| Offset | Local time | Price |")
        w("|---:|---|---:|")
        for sample in tick_walk["samples"]:
            w(f"| {sample.get('offset_seconds')}s | {sample.get('local')} | {_fmt_num(sample.get('price'), 2)} |")
        w("")
    context_card = result.get("context_card")
    if isinstance(context_card, Mapping):
        w("## Context card")
        w("")
        w(render_context_card_markdown(context_card))
        w("")
    if isinstance(risk_decision, Mapping) and risk_decision:
        w("## Risk engine decision")
        w("")
        w("| Field | Value |")
        w("|---|---|")
        w(f"| Mode / base / stake | {risk_decision.get('stake_mode')} / {_fmt_money(risk_decision.get('base_stake'))} / {_fmt_money(risk_decision.get('stake'))} |")
        w(f"| Multiplier / level / reason | {risk_decision.get('multiplier')} / {risk_decision.get('level')} / {risk_decision.get('reason')} |")
        w(f"| Probability / band | {_fmt_pct(risk_decision.get('probability_used'))} / {risk_decision.get('probability_band')} (cap {risk_decision.get('band_cap')}) |")
        w(f"| Conviction / cap applied | {risk_decision.get('conviction')} / {risk_decision.get('cap_applied')} |")
        w("")
    if isinstance(decision_journal, Mapping) and decision_journal:
        w("## Decision journal")
        w("")
        w("| Field | Value |")
        w("|---|---|")
        w(f"| Decision id | `{decision_journal.get('decision_id')}` |")
        w(f"| Action / reason | {decision_journal.get('action')} / {decision_journal.get('primary_reason')} |")
        w(f"| Reason codes | {decision_journal.get('reason_codes')} |")
        w(f"| Workflow / policy / engine | {decision_journal.get('workflow')} / {decision_journal.get('execution_policy')} / {decision_journal.get('engine_mode')} |")
        w(f"| Decision source | {decision_journal.get('decision_source')} |")
        w(f"| Score / probability / band | {decision_journal.get('manual_score')} / {_fmt_pct(decision_journal.get('manual_probability'))} / {decision_journal.get('probability_band')} |")
        w(f"| Rank / clear winner / conflict | {decision_journal.get('candidate_rank')} / {decision_journal.get('clear_winner')} / {decision_journal.get('signal_conflict')} |")
        if decision_journal.get("profile_id"):
            w(f"| Profile | {decision_journal.get('profile_id')} |")
        if decision_journal.get("condition_key") or decision_journal.get("condition"):
            w(f"| Condition | key={decision_journal.get('condition_key')}, action={decision_journal.get('condition_action')} |")
        if decision_journal.get("playbook_id") or decision_journal.get("playbook"):
            w(f"| Playbook | {decision_journal.get('playbook_id')} / {decision_journal.get('playbook_status')} / {decision_journal.get('playbook_decision')} (band {decision_journal.get('probability_band')}, p={_fmt_pct(decision_journal.get('playbook_probability'))}) |")
        if decision_journal.get("_label") or decision_journal.get("outcome") is not None:
            w(f"| Journal label | {decision_journal.get('_label') or decision_journal.get('outcome')} |")
        w("")
    model_receipt = result.get("model_receipt") or {}
    if isinstance(model_receipt, Mapping) and model_receipt:
        w("## Model receipt (generic)")
        w("")
        w("| Field | Value |")
        w("|---|---|")
        for key, value in sorted(model_receipt.items()):
            if isinstance(value, (str, int, float, bool)) or value is None:
                w(f"| {key} | {value} |")
            else:
                w(f"| {key} | `{json.dumps(value, sort_keys=True, default=str)}` |")
        w("")
    w("## Signal and model receipt")
    w("")
    w("| Field | Value |")
    w("|---|---|")
    w(f"| Event | {signal.get('event_id')} — {signal.get('event_name')} |")
    w(f"| Reading / trigger | {signal.get('reading')} / {signal.get('trigger_level')} |")
    w(f"| Direction / setup | {signal.get('direction')} / {signal.get('setup_type')} |")
    w(f"| Signal time | {signal.get('signal_time_local')} ({signal.get('signal_time_utc')}) |")
    w(f"| Signal price | {_fmt_num(signal.get('signal_price'), 2)} |")
    w(f"| Admission | admitted={signal.get('admitted')}, reason={signal.get('admission_reason')} |")
    levels = signal.get("levels") or {}
    if levels:
        w(f"| Levels | ATR7={_fmt_num(levels.get('atr_7'), 4)}, high3={_fmt_num(levels.get('high_3'), 2)}, low3={_fmt_num(levels.get('low_3'), 2)}, POC3={_fmt_num(levels.get('poc_3'), 2)}, VAH3={_fmt_num(levels.get('vah_3'), 2)}, VAL3={_fmt_num(levels.get('val_3'), 2)} |")
    pkg = model.get("package") or {}
    if pkg:
        w(
            f"| Package | {pkg.get('version')} ({pkg.get('promotion_scope')}), "
            f"generation={pkg.get('model_generation') or 'n/a'}, "
            f"schema={pkg.get('artifact_schema_version')}, "
            f"feature_schema={pkg.get('feature_schema_version') or 'n/a'}, "
            f"manifest `{pkg.get('manifest')}` |"
        )
    if chain.get("available"):
        w(f"| Chain | {chain.get('chain')}, losses={chain.get('consecutive_losses')}, last={chain.get('last_outcome')} |")
        w(f"| Chain note | {chain.get('admission_note')} |")
    w("")
    if attribution.get("available"):
        directional_attr = attribution.get("directional") or {}
        filter_attr = attribution.get("filter") or {}
        if directional_attr.get("available"):
            w("### Directional attribution")
            w("")
            w(f"Intercept {_fmt_num(directional_attr.get('intercept'), 4)}, logit {_fmt_num(directional_attr.get('logit'), 4)}, reconstructed p={_fmt_pct(directional_attr.get('reconstructed_probability'))}.")
            w("")
            w("| Feature | Value | Contribution |")
            w("|---|---:|---:|")
            for term in (directional_attr.get("terms") or [])[:12]:
                w(f"| {_friendly_feature(str(term.get('feature')))} | {_fmt_num(term.get('value'), 3, signed=True)} | {_fmt_num(term.get('contribution'), 3, signed=True)} |")
            w("")
        if filter_attr.get("available"):
            w("### Filter attribution")
            w("")
            w(f"Intercept {_fmt_num(filter_attr.get('intercept'), 4)}, logit {_fmt_num(filter_attr.get('logit'), 4)}, reconstructed p={_fmt_pct(filter_attr.get('reconstructed_probability'))}.")
            w("")
            w("| Feature | Value | Contribution |")
            w("|---|---:|---:|")
            for term in (filter_attr.get("terms") or [])[:8]:
                w(f"| {_friendly_feature(str(term.get('feature')))} | {_fmt_num(term.get('value'), 3, signed=True)} | {_fmt_num(term.get('contribution'), 3, signed=True)} |")
            w("")
    else:
        w(f"Attribution unavailable: {attribution.get('reason')}")
        w("")
    if model.get("explanation"):
        w("### Model read")
        w("")
        for sentence in model["explanation"]:
            w(f"- {sentence}")
        w("")
    w("## Execution audit")
    w("")
    if not execution.get("available"):
        w(str(execution.get("note")))
        w("")
        w(f"Hypothetical expiry: {execution.get('hypothetical_expiry_time_local')} ({execution.get('hypothetical_expiry_time_utc')}).")
    else:
        w("| Field | Value |")
        w("|---|---|")
        w(f"| Request / option / balance | {execution.get('request_id')} / {execution.get('option_id')} / {execution.get('balance_id')} |")
        w(f"| Broker created / expiry | {execution.get('broker_created_local')} / {execution.get('broker_expiry_local')} |")
        w(f"| Fill vs signal | {_fmt_num(execution.get('fill_slippage_points'), 4, signed=True)} pts |")
        w(f"| Settlement | {execution.get('settlement_time_local')} · source={execution.get('settlement_source')} |")
        w(f"| Clean | {execution.get('clean')} |")
        w("")
        w("| Check | Status | Detail |")
        w("|---|---|---|")
        for check in execution.get("checks") or []:
            w(f"| {check.get('check')} | {check.get('status')} | {check.get('detail')} |")
        w("")
        w(f"**Anomalies:** {', '.join(execution.get('anomalies') or []) or 'none'}")
    w("")
    w("## Price reconstruction")
    w("")
    w("| Metric | Value |")
    w("|---|---:|")
    w(f"| Ticks during contract | {price.get('ticks_during')} |")
    w(f"| Max favorable excursion | {_fmt_num(price.get('mfe_points'), 2, signed=True)} pts |")
    w(f"| Max adverse excursion | {_fmt_num(price.get('mae_points'), 2, signed=True)} pts |")
    w(f"| Ticks above / below / at entry | {price.get('ticks_above_entry')} / {price.get('ticks_below_entry')} / {price.get('ticks_at_entry')} |")
    w("")
    w("### Key ticks")
    w("")
    w("| Offset | Local time | Price | Move vs entry |")
    w("|---:|---|---:|---:|")
    for tick in price.get("key_ticks") or []:
        w(f"| T{tick.get('offset_seconds'):+d}s | {tick.get('local')} | {_fmt_num(tick.get('price'), 2)} | {_fmt_num(tick.get('move_from_entry'), 2, signed=True)} |")
    w("")
    if price.get("post_expiry_ticks"):
        w("### Post-expiry follow-through")
        w("")
        w("| Offset from expiry | Local time | Price |")
        w("|---:|---|---:|")
        for tick in price.get("post_expiry_ticks") or []:
            w(f"| +{tick.get('offset_seconds')}s | {tick.get('local')} | {_fmt_num(tick.get('price'), 2)} |")
        w("")
    w("## Market context")
    w("")
    w("| Horizon | Move before trigger | Start → trigger |")
    w("|---|---:|---|")
    for label, item in (context.get("trends") or {}).items():
        if item.get("available"):
            w(f"| {label} | {_fmt_num(item.get('change'), 2, signed=True)} pts | {_fmt_num(item.get('start_price'), 2)} → {_fmt_num(item.get('trigger_price'), 2)} |")
        else:
            w(f"| {label} | n/a | n/a |")
    w("")
    session = context.get("session") or {}
    schedule = session.get("schedule") or {}
    w(f"- Local hour: {session.get('local_hour')}; UTC hour: {session.get('utc_hour')}; bucket: {session.get('session_bucket_utc')}")
    if schedule.get("available"):
        w(f"- Schedule: open={schedule.get('is_open')}, entry_allowed={schedule.get('entry_allowed')}, seconds_to_close={schedule.get('seconds_to_close')}")
    w("")
    bars = context.get("bars_1m") or []
    if bars:
        w("### One-minute bars")
        w("")
        w("| Local | O | H | L | C | Range | Ticks |")
        w("|---|---:|---:|---:|---:|---:|---:|")
        for bar in bars:
            w(f"| {bar.get('local')} | {_fmt_num(bar.get('open'), 2)} | {_fmt_num(bar.get('high'), 2)} | {_fmt_num(bar.get('low'), 2)} | {_fmt_num(bar.get('close'), 2)} | {_fmt_num(bar.get('range'), 2)} | {bar.get('ticks')} |")
        w("")
    w("## Candidates and funnel")
    w("")
    same = candidates.get("same_trigger") or []
    if same:
        w("| Candidate | Event / dir / reading / trigger | Dir p | Filter p | Admitted | Reason | Hypothetical |")
        w("|---|---|---:|---:|---|---|---|")
        for item in same:
            w(f"| {item.get('candidate_id')} | ev{item.get('event_id')} {item.get('direction')} {item.get('reading')} {item.get('trigger_level')} | {_fmt_num(item.get('directional_probability'), 4)} | {_fmt_num(item.get('filter_probability'), 4)} | {item.get('admitted')} | {item.get('reason')} | {item.get('hypothetical_outcome') or 'n/a'} |")
        w("")
    counts = candidates.get("nearby_reason_counts") or {}
    if counts:
        w(f"Nearby candidates by reason: `{counts}`")
        w("")
    cf = candidates.get("counterfactual") or {}
    opposite = cf.get("opposite_side_from_ticks")
    if opposite:
        w(f"- Opposite side ({cf.get('opposite_side')}): {_fmt_num(opposite.get('delta_price'), 2, signed=True)} pts → hypothetical {'WIN' if opposite.get('win') else 'LOSS'} (ticks)")
        w("")
    w("## Historical analogs")
    w("")
    if analogs.get("available"):
        for match in analogs.get("matches") or []:
            setup = match.get("same_setup") or {}
            bucket = match.get("probability_bucket") or {}
            w(f"### {match.get('name')} — {match.get('kind')} (chain `{match.get('chain')}`)")
            w("")
            w("| Cohort | Trades | Win rate | PnL $1 |")
            w("|---|---:|---:|---:|")
            w(f"| Same event/reading/side/trigger | {setup.get('trades')} | {_fmt_pct(setup.get('win_rate'))} | {_fmt_money(setup.get('pnl_stake1'))} |")
            w(f"| Probability bucket {bucket.get('low')}–{bucket.get('high')} | {bucket.get('trades')} | {_fmt_pct(bucket.get('win_rate'))} | {_fmt_money(bucket.get('pnl_stake1'))} |")
            w("")
    else:
        w(str(analogs.get("reason") or "not available"))
        w("")
    w("## Evidence")
    w("")
    for key, value in (result.get("sources") or {}).items():
        if value:
            w(f"- `{key}`: `{value}`")
    w("")
    w("## Caveats")
    w("")
    for caveat in result.get("caveats") or []:
        w(f"- {caveat}")
    return "\n".join(lines) + "\n"
