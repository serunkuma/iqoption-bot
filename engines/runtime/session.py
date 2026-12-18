"""One run's bookkeeping.

The runner owns wiring; this module owns the identity, payload, journals,
status reporter, and finalisation every lane needs. Paper, demo, and replay all
open a ``RunSession``, so a field added to ``run.json`` is added once.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from engines.runtime.provenance import (
    REPORT_SCHEMA_VERSION,
    code_commit,
    finalize_report,
)
from engines.storage.candidates import build_candidate_ledger
from engines.storage.decisions import DecisionJournal
from engines.storage.lane_layout import (
    consolidate_candidate_ledger,
    consolidate_decision_journal,
    run_directory,
)
from engines.storage.journals import RunJournals
from engines.storage.runs import RunStore
from engines.telemetry.logging import attach_run_log, detach_run_log
from engines.telemetry.status import StatusReporter

from settings import Settings

LOGGER = logging.getLogger("iqoption_bot")


def new_run_id(asset: str, prefix: str = "paper") -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    raw = f"{stamp}-{prefix}-{asset}"
    return "".join(char if char.isalnum() or char in "-_." else "_" for char in raw)


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def broker_journal_path(settings: Settings) -> Path:
    kind = str(getattr(settings, "account_kind", "") or "").strip()
    if kind == "live":
        return Path(settings.execution.live_journal_path)
    if kind == "demo":
        demo_journal = getattr(settings.execution, "demo_journal_path", None)
        if demo_journal is not None:
            return Path(demo_journal)
    if settings.mode == "live":
        return Path(settings.execution.live_journal_path)
    if settings.mode == "demo":
        demo_journal = getattr(settings.execution, "demo_journal_path", None)
        if demo_journal is not None:
            return Path(demo_journal)
    return settings.storage.data_root / "trade" / "orders.jsonl"


def ledger_dir(settings: Settings, run_id: str) -> Path:
    return settings.storage.ledger_root / settings.mode / run_id


def lane_metadata(
    settings: Settings, *, lane: Any, calibration: Any
) -> Dict[str, Any]:
    """Asset, signal, calibration, and package for one lane.

    ``settings`` is the lane's own view, so ``settings.asset`` and
    ``settings.signal`` name that lane's asset and engine.
    """

    signal = settings.signal
    if signal.calibration_path is not None:
        calibration_path = settings.resolve(signal.calibration_path)
        calibration_meta = {
            "path": str(calibration_path),
            "sha256": file_hash(calibration_path),
            "sources": list(calibration.sources),
            "signal_set": getattr(signal, "signal_set", ""),
        }
    else:
        calibration_meta = {
            "path": (
                f"inline:{getattr(signal, 'signal_set', '')}:"
                f"{settings.asset.symbol}"
            ),
            "sha256": settings.settings_hash(),
            "sources": list(calibration.sources),
            "signal_set": getattr(signal, "signal_set", ""),
        }
    tier = getattr(calibration, "trained_tier", None)
    trained_profile_id = getattr(calibration, "trained_profile_id", None)
    admission = getattr(calibration, "trained_admission", None)
    if tier or trained_profile_id or admission:
        calibration_meta.update(
            {
                "trained_tier": tier,
                "trained_profile_id": trained_profile_id,
                "trained_admission": (
                    dict(admission) if isinstance(admission, Mapping) else {}
                ),
                "signal_cooldown_seconds": float(
                    getattr(calibration, "signal_cooldown_seconds", 60.0)
                ),
            }
        )
    package = lane.package
    return {
        "asset": {
            "active_id": settings.asset.active_id,
            "symbol": settings.asset.symbol,
            "display_name": settings.asset.display_name,
        },
        "signal": {
            "engine": lane.engine,
            "mode": lane.mode,
            "payout_rate": settings.execution.payout,
            "feature_schema_version": lane.feature_schema_version,
        },
        "calibration": calibration_meta,
        "package": (
            {
                "manifest": str(package.manifest_path),
                "artifact_path": str(package.artifact_path),
                "version": package.version,
                "promotion_scope": package.promotion_scope,
            }
            if package is not None
            else None
        ),
    }


def run_metadata(
    settings: Settings,
    *,
    run_id: str,
    lane: Any,
    calibration: Any,
    plans: Optional[Sequence[Any]] = None,
) -> Dict[str, Any]:
    adapter = (
        "signal_only"
        if getattr(settings.execution, "signal_only", False)
        else "paper"
        if settings.mode == "paper"
        else "blitz_live"
        if settings.mode == "live"
        else "blitz_demo"
    )
    primary = lane_metadata(settings, lane=lane, calibration=calibration)
    payload = {
        "run_id": run_id,
        "mode": settings.mode,
        "account": getattr(settings, "account_name", ""),
        "account_kind": getattr(settings, "account_kind", ""),
        "signal_set": getattr(settings, "signal_set_name", ""),
        "lane_set_name": getattr(settings, "lane_set_name", None),
        "lane_set_path": (
            str(settings.lane_set_path)
            if getattr(settings, "lane_set_path", None) is not None
            else None
        ),
        "lane_set_sha256": getattr(settings, "lane_set_sha256", None),
        "lane_selection_source": getattr(settings, "lane_selection_source", "catalog"),
        "excluded_lanes": list(getattr(settings, "excluded_lanes", ()) or ()),
        "lanes_selected": list(settings.symbols),
        "status": "starting",
        "started_at": iso_now(),
        "code_commit": code_commit(settings.repo_root),
        "report_schema_version": REPORT_SCHEMA_VERSION,
        "asset": primary["asset"],
        "lanes": [
            {"symbol": plan.settings.asset.symbol, **lane_metadata(
                plan.settings, lane=plan.lane, calibration=plan.calibration
            )}
            for plan in (plans or [])
        ],
        "execution": {
            "adapter": adapter,
            "bridge": {
                "host": settings.bridge.host,
                "port": settings.bridge.port,
            },
            "stake": settings.execution.stake,
            "payout": settings.execution.payout,
            "min_payout": settings.execution.min_payout,
            "max_open_trades": settings.execution.max_open_trades,
            "configured_max_open_trades": int(
                getattr(
                    settings,
                    "configured_max_open_trades",
                    settings.execution.max_open_trades,
                )
                or 0
            ),
            "max_open_trades_per_asset": getattr(
                settings.execution, "max_open_trades_per_asset", 1
            ),
            "cooldown_seconds": settings.execution.cooldown_seconds,
            "demo_only": settings.execution.demo_only,
            "signal_only": bool(getattr(settings.execution, "signal_only", False)),
            "kill_switch_path": str(settings.execution.kill_switch_path),
            "broker_journal": str(broker_journal_path(settings)),
            "martingale": (
                {
                    "enabled": settings.execution.martingale.enabled,
                    "payout_rate": settings.execution.martingale.payout_rate,
                    "max_level": settings.execution.martingale.max_level,
                    "amounts": settings.execution.martingale.amount_map(),
                    "on_bust": settings.execution.martingale.on_bust,
                    "halt_scope": settings.execution.martingale.halt_scope,
                }
                if hasattr(settings.execution, "martingale")
                else None
            ),
        },
        "settings": settings.to_dict(),
    }
    payload["signal"] = primary["signal"]
    payload["calibration"] = primary["calibration"]
    payload["package"] = primary["package"]
    return payload


def execution_fields(execution: Any) -> Dict[str, Any]:
    status = getattr(execution, "status", None)
    if callable(status):
        try:
            payload = dict(status())
        except Exception:
            return {}
        guard = payload.pop("guard", None)
        if isinstance(guard, dict):
            payload["net_pnl"] = guard.get("net_pnl")
            payload["halted"] = guard.get("halted")
        return payload
    return {"open_trade": bool(getattr(execution, "active_trade", None))}


@dataclass
class RunSession:
    """Identity, journals, and finalisation for one run."""

    settings: Settings
    lane: Any
    calibration: Any
    run_id: str
    run_store: RunStore
    journals: RunJournals
    status: StatusReporter
    payload: Dict[str, Any]
    ledger: Any
    decisions: Any = None
    lane_ledgers: Dict[str, Any] = field(default_factory=dict)
    lane_decisions: Dict[str, Any] = field(default_factory=dict)
    counters: Counter = field(default_factory=Counter)
    log_handler: Any = None
    _closed: bool = False

    @classmethod
    def open(
        cls,
        settings: Settings,
        *,
        lane: Any,
        calibration: Any,
        prefix: str,
        include_ticks: bool,
        with_ledger: bool = True,
        plans: Optional[Sequence[Any]] = None,
    ) -> "RunSession":
        run_id = new_run_id(settings.asset.symbol, prefix=prefix)
        run_store = RunStore(settings.storage.run_root, run_id)
        log_handler = attach_run_log(run_store.run_dir)
        journals = RunJournals(run_store.run_dir, include_ticks=include_ticks)
        status = StatusReporter(run_store, LOGGER, events=journals.events)
        lane_ledgers: Dict[str, Any] = {}
        lane_decisions: Dict[str, Any] = {}
        if with_ledger:
            if plans:
                lane_specs = [
                    (
                        plan.symbol,
                        getattr(plan.lane, "feature_schema_version", ""),
                    )
                    for plan in plans
                ]
            else:
                lane_specs = [
                    (
                        settings.asset.symbol,
                        getattr(lane, "feature_schema_version", ""),
                    )
                ]
            settings_hash = settings.settings_hash()
            for symbol, feature_schema in lane_specs:
                lane_ledgers[symbol] = build_candidate_ledger(
                    settings,
                    run_id=run_id,
                    settings_hash=settings_hash,
                    feature_schema_version=feature_schema,
                    assets=[symbol],
                    lane=symbol,
                )
                lane_decisions[symbol] = DecisionJournal(
                    source=settings.mode,
                    run_id=run_id,
                    root=settings.storage.decision_root,
                    assets=[symbol],
                    lane=symbol,
                )
        primary_symbol = settings.asset.symbol
        ledger = lane_ledgers.get(primary_symbol)
        decisions = lane_decisions.get(primary_symbol)
        payload = run_metadata(
            settings,
            run_id=run_id,
            lane=lane,
            calibration=calibration,
            plans=plans,
        )
        if decisions is not None:
            payload["decision_journal"] = str(decisions.directory)
        if lane_ledgers:
            payload["lane_storage_layout"] = "per_lane_v1"
            payload["ledgers"] = {
                symbol: str(item.directory)
                for symbol, item in lane_ledgers.items()
            }
            payload["decision_journals"] = {
                symbol: str(item.directory)
                for symbol, item in lane_decisions.items()
            }
        return cls(
            settings=settings,
            lane=lane,
            calibration=calibration,
            run_id=run_id,
            run_store=run_store,
            journals=journals,
            status=status,
            payload=payload,
            ledger=ledger,
            decisions=decisions,
            lane_ledgers=lane_ledgers,
            lane_decisions=lane_decisions,
            log_handler=log_handler,
        )

    def ledger_for(self, symbol: str) -> Any:
        try:
            return self.lane_ledgers[str(symbol)]
        except KeyError as exc:
            raise KeyError(f"no candidate ledger for lane {symbol!r}") from exc

    def decision_journal_for(self, symbol: str) -> Any:
        try:
            return self.lane_decisions[str(symbol)]
        except KeyError as exc:
            raise KeyError(f"no decision journal for lane {symbol!r}") from exc

    # Backward-compatible alias.
    def decisions_for(self, symbol: str) -> Any:
        return self.decision_journal_for(symbol)

    def record_execution(self, execution: Any) -> None:
        block = self.payload.setdefault("execution", {})
        block.update(execution_fields(execution))

    def write(self) -> None:
        self.run_store.write_run(self.payload)

    def finish(
        self,
        *,
        failed: bool,
        archive: Optional[Path],
        readiness: Mapping[str, Any],
        extra: Optional[Mapping[str, Any]] = None,
        execution: Any = None,
        broker_journal: Optional[Path] = None,
        shutdown_reason: str = "finished",
    ) -> str:
        """Close journals, stamp the payload, and write the report.

        Safe to call once: the second call is a no-op that returns the status.
        """

        status_value = "failed" if failed else "finished"
        if self._closed:
            return status_value
        self._closed = True
        self.journals.close()
        seen_decisions: set[int] = set()
        for journal in [self.decisions, *self.lane_decisions.values()]:
            if journal is None or id(journal) in seen_decisions:
                continue
            seen_decisions.add(id(journal))
            try:
                journal.close()
            except Exception:
                LOGGER.exception("Decision journal close failed")
        seen_ledgers: set[int] = set()
        for ledger in [self.ledger, *self.lane_ledgers.values()]:
            if ledger is None or id(ledger) in seen_ledgers:
                continue
            seen_ledgers.add(id(ledger))
            try:
                ledger.close()
            except Exception:
                LOGGER.exception("Candidate ledger close failed")
        consolidation: Dict[str, Any] = {}
        if self.lane_ledgers:
            ledger_run_dir = run_directory(
                self.settings.storage.ledger_root,
                self.settings.mode,
                self.run_id,
            )
            decision_run_dir = run_directory(
                self.settings.storage.decision_root,
                self.settings.mode,
                self.run_id,
            )
            try:
                consolidation["ledger"] = consolidate_candidate_ledger(
                    ledger_run_dir
                )
            except Exception as exc:
                LOGGER.exception("Candidate ledger consolidation failed")
                consolidation["ledger"] = {
                    "merged": False,
                    "error": str(exc),
                }
            try:
                consolidation["decisions"] = consolidate_decision_journal(
                    decision_run_dir
                )
            except Exception as exc:
                LOGGER.exception("Decision journal consolidation failed")
                consolidation["decisions"] = {
                    "merged": False,
                    "error": str(exc),
                }
            self.payload["journal_consolidation"] = consolidation
        finished_at = iso_now()
        runtime_seconds = 0.0
        try:
            started = datetime.fromisoformat(
                str(self.payload.get("started_at", "")).replace("Z", "+00:00")
            )
            ended = datetime.fromisoformat(finished_at)
            runtime_seconds = max(0.0, (ended - started).total_seconds())
        except (TypeError, ValueError):
            runtime_seconds = 0.0
        self.payload.update(
            {
                "status": status_value,
                "finished_at": finished_at,
                "runtime_seconds": runtime_seconds,
                "shutdown_reason": str(shutdown_reason or "finished"),
                "session_archive": str(archive) if archive is not None else None,
                "counters": dict(self.counters),
                "readiness": dict(readiness),
            }
        )
        if extra:
            self.payload.update(dict(extra))
        if execution is not None:
            self.record_execution(execution)
        self.run_store.write_run(self.payload)
        if self.settings.reporting.enabled:
            try:
                finalize_report(
                    self.settings,
                    self.run_store,
                    self.payload,
                    run_id=self.run_id,
                    broker_journal=broker_journal,
                    ledger_dir=ledger_dir(self.settings, self.run_id),
                    shutdown_reason=str(shutdown_reason or "finished"),
                )
                self.run_store.write_run(self.payload)
            except Exception:
                LOGGER.exception("run report failed")
        summary_path = self._write_summary()
        self._write_final_status(status_value, str(shutdown_reason or "finished"), summary_path)
        return status_value

    def _write_summary(self) -> Path:
        """Write the small, stable session artifact used by dashboards."""

        payload = self.payload
        summary = {
            "schema_version": 1,
            "run_id": self.run_id,
            "mode": payload.get("mode"),
            "asset": payload.get("asset"),
            "lanes": payload.get("lanes"),
            "status": payload.get("status"),
            "started_at": payload.get("started_at"),
            "finished_at": payload.get("finished_at"),
            "runtime_seconds": payload.get("runtime_seconds"),
            "shutdown_reason": payload.get("shutdown_reason"),
            "counters": payload.get("counters"),
            "readiness": payload.get("readiness"),
            "execution": payload.get("execution"),
            "portfolio": payload.get("portfolio"),
            "session_stats": payload.get("session_stats"),
            "report": payload.get("report"),
        }
        target = self.run_store.run_dir / "summary.json"
        try:
            target.write_text(
                json.dumps(summary, indent=2, sort_keys=True, default=str) + "\n",
                encoding="utf-8",
            )
            payload["session_summary"] = str(target)
            self.run_store.write_run(self.payload)
        except OSError:
            LOGGER.exception("session summary write failed")
        return target

    def _write_final_status(
        self,
        status_value: str,
        shutdown_reason: str,
        summary_path: Path,
    ) -> None:
        payload = {
            "run_id": self.run_id,
            "status": status_value,
            "mode": self.payload.get("mode"),
            "asset": self.payload.get("asset", {}).get("symbol"),
            "shutdown_reason": shutdown_reason,
            "counters": self.payload.get("counters", {}),
            "readiness": self.payload.get("readiness", {}),
            "lanes": self.payload.get("lanes"),
            "failed_lanes": self.payload.get("failed_lanes"),
            "portfolio": self.payload.get("portfolio"),
            "report": self.payload.get("report", {}),
            "summary": str(summary_path),
            "updated_at": iso_now(),
        }
        try:
            self.status.finish(payload)
        except Exception:
            LOGGER.exception("final status write failed")

    def close(self) -> None:
        if self.log_handler is not None:
            detach_run_log(self.log_handler)
            self.log_handler = None


__all__ = [
    "RunSession",
    "broker_journal_path",
    "execution_fields",
    "file_hash",
    "iso_now",
    "ledger_dir",
    "new_run_id",
    "run_metadata",
]
