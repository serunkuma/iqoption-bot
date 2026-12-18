"""Run reporting: summary, breakdowns, and broker reconciliation.

The report is built from the run journals only. It never re-simulates a trade
and never invents an outcome: a trade that has no settlement stays in the
unresolved count.
"""

from __future__ import annotations

import html
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from engines.storage.lane_layout import read_files

REPORT_SCHEMA_VERSION = 1


def _read_jsonl(path: Path) -> List[dict[str, Any]]:
    rows: List[dict[str, Any]] = []
    if not path.is_file():
        return rows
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
    return rows


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _latest_trades(rows: Iterable[Mapping[str, Any]]) -> List[dict[str, Any]]:
    trades: Dict[str, dict[str, Any]] = {}
    for row in rows:
        trade_id = str(row.get("trade_id", ""))
        if not trade_id:
            continue
        trades[trade_id] = dict(row)
    return sorted(trades.values(), key=lambda row: float(row.get("entry_time") or 0.0))


def _hour(epoch: Any) -> str:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H")
    except (TypeError, ValueError, OSError):
        return "unknown"


def _day(epoch: Any) -> str:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return "unknown"


@dataclass(frozen=True)
class ReconciliationIssue:
    kind: str
    trade_id: str
    option_id: Optional[int]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "trade_id": self.trade_id,
            "option_id": self.option_id,
            "detail": self.detail,
        }


@dataclass
class RunReport:
    run_id: str = ""
    asset: str = ""
    mode: str = ""
    engine: str = ""
    lanes: List[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    runtime_seconds: float = 0.0
    shutdown_reason: str = ""
    signals: int = 0
    events: Dict[str, int] = field(default_factory=dict)
    orders_intent: int = 0
    orders_confirmed: int = 0
    orders_rejected: int = 0
    orders_unconfirmed: int = 0
    trades_total: int = 0
    resolved: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0
    unknown: int = 0
    unresolved: int = 0
    win_rate: Optional[float] = None
    net: float = 0.0
    ev_per_trade: Optional[float] = None
    ev_pct: Optional[float] = None
    avg_payout: Optional[float] = None
    avg_stake: Optional[float] = None
    avg_fill_delay_seconds: Optional[float] = None
    avg_hold_seconds: Optional[float] = None
    hourly: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    daily: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    by_asset: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    by_level: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    candidates: Dict[str, Any] = field(default_factory=dict)
    reconciliation: Dict[str, Any] = field(default_factory=dict)
    issues: List[ReconciliationIssue] = field(default_factory=list)
    context: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "metadata": {
                "run_id": self.run_id,
                "report_schema_version": REPORT_SCHEMA_VERSION,
                "asset": self.asset,
                "lanes": list(self.lanes),
                "mode": self.mode,
                "engine": self.engine,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "runtime_seconds": self.runtime_seconds,
                "shutdown_reason": self.shutdown_reason,
            },
            "summary": {
                "signals": self.signals,
                "execution_rate": (
                    self.trades_total / self.signals if self.signals else None
                ),
                "orders_intent": self.orders_intent,
                "orders_confirmed": self.orders_confirmed,
                "orders_rejected": self.orders_rejected,
                "orders_unconfirmed": self.orders_unconfirmed,
                "trades_total": self.trades_total,
                "resolved": self.resolved,
                "wins": self.wins,
                "losses": self.losses,
                "draws": self.draws,
                "unknown": self.unknown,
                "unresolved": self.unresolved,
                "win_rate": self.win_rate,
                "net": round(self.net, 4),
                "ev_per_trade": self.ev_per_trade,
                "ev_pct": self.ev_pct,
                "avg_payout": self.avg_payout,
                "avg_stake": self.avg_stake,
                "avg_fill_delay_seconds": self.avg_fill_delay_seconds,
                "avg_hold_seconds": self.avg_hold_seconds,
            },
            "events": dict(sorted(self.events.items())),
            "hourly": self.hourly,
            "daily": self.daily,
            "by_asset": self.by_asset,
            "by_level": self.by_level,
            "candidates": self.candidates,
            "reconciliation": self.reconciliation,
            "issues": [issue.to_dict() for issue in self.issues],
            "context": self.context,
        }

    # -- rendering ---------------------------------------------------------

    def render_markdown(self) -> str:
        def pct(value: Optional[float]) -> str:
            return "n/a" if value is None else f"{value * 100:.2f}%"

        lines = [
            f"# Run {self.run_id}",
            "",
            f"- Asset: {self.asset}",
            f"- Lanes: {', '.join(self.lanes) if self.lanes else self.asset}",
            f"- Mode: {self.mode}",
            f"- Engine: {self.engine}",
            f"- Started: {self.started_at}",
            f"- Finished: {self.finished_at}",
            f"- Runtime: {self.runtime_seconds:.0f}s",
            f"- Shutdown: {self.shutdown_reason or 'unknown'}",
            "",
            "## Summary",
            "",
            "| Metric | Value |",
            "|---|---:|",
            f"| Signals | {self.signals} |",
            f"| Execution rate | {pct(self.trades_total / self.signals if self.signals else None)} |",
            f"| Orders intent / confirmed / rejected / unconfirmed | "
            f"{self.orders_intent} / {self.orders_confirmed} / "
            f"{self.orders_rejected} / {self.orders_unconfirmed} |",
            f"| Trades | {self.trades_total} |",
            f"| Resolved / unresolved | {self.resolved} / {self.unresolved} |",
            f"| Wins / losses / draws / unknown | "
            f"{self.wins} / {self.losses} / {self.draws} / {self.unknown} |",
            f"| Win rate | {pct(self.win_rate)} |",
            f"| Net | {self.net:+.4f} |",
            f"| EV per trade | {pct(self.ev_pct)} |",
            f"| Avg payout | {pct(self.avg_payout)} |",
            f"| Avg stake | {self.avg_stake if self.avg_stake is not None else 'n/a'} |",
            f"| Avg fill delay | "
            f"{self.avg_fill_delay_seconds if self.avg_fill_delay_seconds is not None else 'n/a'}s |",
            f"| Avg hold | "
            f"{self.avg_hold_seconds if self.avg_hold_seconds is not None else 'n/a'}s |",
            "",
        ]
        if self.by_asset:
            lines.extend(
                [
                    "## By asset",
                    "",
                    "| Asset | Trades | Wins | Losses | Unresolved | Net |",
                    "|---|---:|---:|---:|---:|---:|",
                ]
            )
            for name, bucket in self.by_asset.items():
                lines.append(
                    f"| {name} | {bucket['trades']} | {bucket['wins']} | "
                    f"{bucket['losses']} | {bucket['unresolved']} | "
                    f"{bucket['net']:+.4f} |"
                )
            lines.append("")
        if self.by_level:
            lines.extend(
                [
                    "## By martingale level",
                    "",
                    "| Level | Trades | Wins | Losses | Draws | Net |",
                    "|---|---:|---:|---:|---:|---:|",
                ]
            )
            for name, bucket in self.by_level.items():
                lines.append(
                    f"| {name} | {bucket['trades']} | {bucket['wins']} | "
                    f"{bucket['losses']} | {bucket['draws']} | "
                    f"{bucket['net']:+.4f} |"
                )
            lines.append("")
        if self.hourly:
            lines.extend(["## Hourly", "", "| Hour | Trades | Wins | Losses | Net |", "|---|---:|---:|---:|---:|"])
            for name, bucket in self.hourly.items():
                lines.append(
                    f"| {name} | {bucket['trades']} | {bucket['wins']} | "
                    f"{bucket['losses']} | {bucket['net']:+.4f} |"
                )
            lines.append("")
        if self.candidates:
            lines.extend(
                [
                    "## Candidates",
                    "",
                    f"- Total: {self.candidates.get('total', 0)}",
                    f"- Admitted: {self.candidates.get('admitted', 0)}",
                    f"- Rejected: {self.candidates.get('rejected', 0)}",
                    f"- Feature schemas: {self.candidates.get('feature_schemas', {})}",
                    "",
                ]
            )
            reasons = self.candidates.get("reasons") or {}
            if reasons:
                lines.extend(["| Reason | Count |", "|---|---:|"])
                for reason, count in reasons.items():
                    lines.append(f"| {reason} | {count} |")
                lines.append("")
        if self.reconciliation:
            lines.extend(
                [
                    "## Reconciliation",
                    "",
                    f"- Broker journal: {self.reconciliation.get('broker_journal', 'n/a')}",
                    f"- Confirmed entries: {self.reconciliation.get('confirmed', 0)}",
                    f"- Settlement entries: {self.reconciliation.get('settlements', 0)}",
                    f"- Issues: {len(self.issues)}",
                    "",
                ]
            )
            if self.issues:
                lines.extend(["| Kind | Trade | Option | Detail |", "|---|---|---|---|"])
                for issue in self.issues:
                    lines.append(
                        f"| {issue.kind} | {issue.trade_id} | "
                        f"{issue.option_id if issue.option_id is not None else '-'} | "
                        f"{issue.detail} |"
                    )
                lines.append("")
        if self.events:
            lines.extend(["## Events", "", "| Kind | Count |", "|---|---:|"])
            for kind, count in sorted(self.events.items()):
                lines.append(f"| {kind} | {count} |")
            lines.append("")
        lines.append("A report is not evidence of an edge.")
        return "\n".join(lines) + "\n"

    def render_html(self) -> str:
        def pct(value: Optional[float]) -> str:
            return "n/a" if value is None else f"{value * 100:.2f}%"

        def esc(value: Any) -> str:
            return html.escape(str(value))

        rows = [
            ("Signals", self.signals),
            ("Orders intent", self.orders_intent),
            ("Orders confirmed", self.orders_confirmed),
            ("Orders rejected", self.orders_rejected),
            ("Orders unconfirmed", self.orders_unconfirmed),
            ("Trades", self.trades_total),
            ("Resolved", self.resolved),
            ("Unresolved", self.unresolved),
            ("Wins", self.wins),
            ("Losses", self.losses),
            ("Draws", self.draws),
            ("Unknown", self.unknown),
            ("Win rate", pct(self.win_rate)),
            ("Net", f"{self.net:+.4f}"),
            ("EV per trade", pct(self.ev_pct)),
            ("Avg payout", pct(self.avg_payout)),
            ("Avg stake", self.avg_stake if self.avg_stake is not None else "n/a"),
        ]
        summary = "".join(
            f"<tr><th>{esc(name)}</th><td>{esc(value)}</td></tr>"
            for name, value in rows
        )
        issues = "".join(
            f"<tr><td>{esc(issue.kind)}</td><td>{esc(issue.trade_id)}</td>"
            f"<td>{esc(issue.option_id)}</td><td>{esc(issue.detail)}</td></tr>"
            for issue in self.issues
        )
        hourly = "".join(
            f"<tr><td>{esc(name)}</td><td>{bucket['trades']}</td>"
            f"<td>{bucket['wins']}</td><td>{bucket['losses']}</td>"
            f"<td>{bucket['net']:+.4f}</td></tr>"
            for name, bucket in self.hourly.items()
        )
        by_asset = "".join(
            f"<tr><td>{esc(name)}</td><td>{bucket['trades']}</td>"
            f"<td>{bucket['wins']}</td><td>{bucket['losses']}</td>"
            f"<td>{bucket['unresolved']}</td>"
            f"<td>{bucket['net']:+.4f}</td></tr>"
            for name, bucket in self.by_asset.items()
        )
        return (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Run {esc(self.run_id)}</title>"
            "<style>body{font-family:system-ui,sans-serif;margin:2rem;color:#1f2933}"
            "table{border-collapse:collapse;margin:1rem 0;min-width:30rem}"
            "th,td{border:1px solid #cbd5e1;padding:.35rem .6rem;text-align:left}"
            "th{background:#f1f5f9}caption{text-align:left;font-weight:600;margin:.5rem 0}"
            "</style></head><body>"
            f"<h1>Run {esc(self.run_id)}</h1>"
            f"<p>{esc(self.asset)} &middot; {esc(self.mode)} &middot; "
            f"{esc(self.engine)} &middot; {esc(self.started_at)} &rarr; "
            f"{esc(self.finished_at)}</p>"
            f"<table><caption>Summary</caption>{summary}</table>"
            + (
                f"<table><caption>By asset</caption><tr><th>Asset</th><th>Trades</th>"
                f"<th>Wins</th><th>Losses</th><th>Unresolved</th><th>Net</th></tr>"
                f"{by_asset}</table>"
                if by_asset
                else ""
            )
            + (
                f"<table><caption>Hourly</caption><tr><th>Hour</th><th>Trades</th>"
                f"<th>Wins</th><th>Losses</th><th>Net</th></tr>{hourly}</table>"
                if hourly
                else ""
            )
            + (
                f"<table><caption>Reconciliation issues</caption><tr><th>Kind</th>"
                f"<th>Trade</th><th>Option</th><th>Detail</th></tr>{issues}</table>"
                if issues
                else "<p>No reconciliation issues.</p>"
            )
            + "<p>A report is not evidence of an edge.</p></body></html>\n"
        )


def build_report(
    run_dir: Path | str,
    *,
    broker_journal: Optional[Path | str] = None,
    ledger_dir: Optional[Path | str] = None,
    shutdown_reason: Optional[str] = None,
) -> RunReport:
    run_dir = Path(run_dir)
    run = _read_json(run_dir / "run.json")
    signals = _read_jsonl(run_dir / "signals.jsonl")
    trades = _latest_trades(_read_jsonl(run_dir / "trades.jsonl"))
    events = _read_jsonl(run_dir / "events.jsonl")

    event_counts: Dict[str, int] = {}
    for row in events:
        kind = str(row.get("kind", ""))
        if kind:
            event_counts[kind] = event_counts.get(kind, 0) + 1

    report = RunReport(
        run_id=str(run.get("run_id", run_dir.name)),
        asset=str(run.get("asset", {}).get("symbol", "")),
        mode=str(run.get("mode", run.get("signal", {}).get("mode", ""))),
        engine=str(run.get("signal", {}).get("engine", "")),
        started_at=str(run.get("started_at", "")),
        finished_at=str(run.get("finished_at", "")),
        shutdown_reason=str(
            shutdown_reason
            if shutdown_reason is not None
            else run.get("shutdown_reason")
            or ""
        ),
        lanes=[
            str(lane.get("symbol") or lane.get("asset", {}).get("symbol", ""))
            for lane in (run.get("lanes") or [])
            if isinstance(lane, dict)
        ],
        signals=len(signals),
        events=event_counts,
        orders_intent=event_counts.get("order_intent", 0),
        orders_confirmed=event_counts.get("order_confirmed", 0),
        orders_rejected=event_counts.get("order_rejected", 0),
        orders_unconfirmed=event_counts.get("order_unconfirmed", 0),
    )
    report.context = {
        "adapter": (run.get("execution") or {}).get("adapter"),
        "account": (run.get("execution") or {}).get("account"),
        "readiness": run.get("readiness"),
        "portfolio": run.get("portfolio"),
        "package": run.get("package"),
        "lanes": run.get("lanes"),
    }
    try:
        start = datetime.fromisoformat(report.started_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(report.finished_at.replace("Z", "+00:00"))
        report.runtime_seconds = max(0.0, (end - start).total_seconds())
    except (TypeError, ValueError):
        report.runtime_seconds = 0.0

    hourly: Dict[str, Dict[str, Any]] = {}
    daily: Dict[str, Dict[str, Any]] = {}
    per_asset: Dict[str, Dict[str, Any]] = {}
    per_level: Dict[str, Dict[str, Any]] = {}
    payouts: List[float] = []
    stakes: List[float] = []
    resolved_stakes: List[float] = []
    fill_delays: List[float] = []
    holds: List[float] = []
    for trade in trades:
        status = str(trade.get("status", ""))
        outcome = trade.get("outcome")
        resolved = status in ("settled", "settled_unknown", "late_estimate")
        asset_key = str(trade.get("asset") or "unknown")
        asset_bucket = per_asset.setdefault(
            asset_key,
            {
                "trades": 0,
                "resolved": 0,
                "unresolved": 0,
                "wins": 0,
                "losses": 0,
                "draws": 0,
                "unknown": 0,
                "net": 0.0,
            },
        )
        asset_bucket["trades"] += 1
        asset_bucket["net"] += float(trade.get("profit") or 0.0)
        try:
            level_key = str(max(1, int(trade.get("martingale_level") or 1)))
        except (TypeError, ValueError):
            level_key = "1"
        level_bucket = per_level.setdefault(
            level_key,
            {
                "trades": 0,
                "wins": 0,
                "losses": 0,
                "draws": 0,
                "net": 0.0,
            },
        )
        level_bucket["trades"] += 1
        level_bucket["net"] += float(trade.get("profit") or 0.0)
        if outcome == "win":
            level_bucket["wins"] += 1
        elif outcome == "loss":
            level_bucket["losses"] += 1
        elif outcome == "draw":
            level_bucket["draws"] += 1
        if resolved:
            report.resolved += 1
            asset_bucket["resolved"] += 1
            if outcome == "win":
                report.wins += 1
                asset_bucket["wins"] += 1
            elif outcome == "loss":
                report.losses += 1
                asset_bucket["losses"] += 1
            elif outcome == "draw":
                report.draws += 1
                asset_bucket["draws"] += 1
            else:
                report.unknown += 1
                asset_bucket["unknown"] += 1
        elif status in ("unresolved", "unresolved_broker"):
            report.unresolved += 1
            asset_bucket["unresolved"] += 1
        report.net += float(trade.get("profit") or 0.0)
        if trade.get("payout") is not None:
            payout = float(trade["payout"])
            # Paper stores a fraction; broker rows also store a fraction.
            payouts.append(payout)
        if trade.get("stake") is not None:
            stake_value = float(trade["stake"])
            stakes.append(stake_value)
            if resolved:
                resolved_stakes.append(stake_value)
        context = trade.get("signal_context") or {}
        signal_time = context.get("signal_timestamp")
        entry_time = trade.get("entry_time")
        if signal_time is not None and entry_time is not None:
            try:
                fill_delays.append(max(0.0, float(entry_time) - float(signal_time)))
            except (TypeError, ValueError):
                pass
        settlement_time = trade.get("settlement_time")
        if settlement_time is not None and entry_time is not None:
            try:
                holds.append(max(0.0, float(settlement_time) - float(entry_time)))
            except (TypeError, ValueError):
                pass

        key_hour = _hour(entry_time)
        bucket = hourly.setdefault(
            key_hour, {"trades": 0, "wins": 0, "losses": 0, "net": 0.0}
        )
        bucket["trades"] += 1
        if outcome == "win":
            bucket["wins"] += 1
        elif outcome == "loss":
            bucket["losses"] += 1
        bucket["net"] += float(trade.get("profit") or 0.0)

        key_day = _day(entry_time)
        day_bucket = daily.setdefault(
            key_day, {"trades": 0, "wins": 0, "losses": 0, "net": 0.0}
        )
        day_bucket["trades"] += 1
        if outcome == "win":
            day_bucket["wins"] += 1
        elif outcome == "loss":
            day_bucket["losses"] += 1
        day_bucket["net"] += float(trade.get("profit") or 0.0)

    # ``trades_total`` counts every opened trade, including unresolved ones;
    # ``resolved``/``unresolved`` split the closes. Only resolved outcomes feed
    # wins/losses/draws and win_rate; an unresolved trade contributes zero to
    # net until a settlement is recorded.
    report.trades_total = len(trades)
    report.hourly = dict(sorted(hourly.items()))
    report.daily = dict(sorted(daily.items()))
    report.by_asset = dict(sorted(per_asset.items()))
    report.by_level = dict(
        sorted(per_level.items(), key=lambda item: int(item[0]) if item[0].isdigit() else 0)
    )
    if report.resolved:
        report.win_rate = report.wins / report.resolved
        report.ev_per_trade = report.net / report.resolved
        if resolved_stakes and sum(resolved_stakes) > 0:
            report.ev_pct = report.net / sum(resolved_stakes)
    if payouts:
        report.avg_payout = sum(payouts) / len(payouts)
    if stakes:
        report.avg_stake = sum(stakes) / len(stakes)
    if fill_delays:
        report.avg_fill_delay_seconds = sum(fill_delays) / len(fill_delays)
    if holds:
        report.avg_hold_seconds = sum(holds) / len(holds)

    report.reconciliation, report.issues = _reconcile(trades, broker_journal)
    report.candidates = _candidate_summary(ledger_dir)
    return report


def _candidate_summary(ledger_dir: Optional[Path | str]) -> Dict[str, Any]:
    if ledger_dir is None:
        return {}
    run_dir = Path(ledger_dir)
    rows: List[dict[str, Any]] = []
    for path in read_files(run_dir, "candidates.jsonl"):
        rows.extend(_read_jsonl(path))
    if not rows:
        return {}
    admitted = sum(1 for row in rows if row.get("admitted") is True)
    reasons: Dict[str, int] = {}
    schemas: Dict[str, int] = {}
    for row in rows:
        reason = str(row.get("reason") or "unknown")
        reasons[reason] = reasons.get(reason, 0) + 1
        schema = str(row.get("feature_schema_version") or "unknown")
        schemas[schema] = schemas.get(schema, 0) + 1
    return {
        "total": len(rows),
        "admitted": admitted,
        "rejected": len(rows) - admitted,
        "reasons": dict(sorted(reasons.items(), key=lambda item: -item[1])),
        "feature_schemas": dict(sorted(schemas.items())),
    }


def _reconcile(
    trades: List[dict[str, Any]],
    broker_journal: Optional[Path | str],
) -> tuple[Dict[str, Any], List[ReconciliationIssue]]:
    path = Path(broker_journal) if broker_journal is not None else None
    details: Dict[str, Any] = {
        "broker_journal": str(path) if path is not None else None,
        "confirmed": 0,
        "settlements": 0,
    }
    issues: List[ReconciliationIssue] = []
    if path is None or not path.is_file():
        return details, issues
    rows = _read_jsonl(path)
    confirmed: Dict[int, dict[str, Any]] = {}
    settlements: Dict[int, dict[str, Any]] = {}
    for row in rows:
        event = row.get("event")
        option_id = row.get("option_id")
        if option_id is None:
            continue
        try:
            key = int(option_id)
        except (TypeError, ValueError):
            continue
        if event == "confirmed":
            confirmed[key] = row
        elif event == "settlement":
            settlements[key] = row
    details["confirmed"] = len(confirmed)
    details["settlements"] = len(settlements)
    unmatched = sorted(set(confirmed) - set(settlements))
    details["unmatched_confirmed"] = len(unmatched)
    details["unmatched_confirmed_ids"] = unmatched

    for trade in trades:
        mode = str(trade.get("mode") or "")
        if mode not in ("demo", "live"):
            continue
        option_value = trade.get("broker_option_id")
        if option_value is None:
            if mode == "demo":
                issues.append(
                    ReconciliationIssue(
                        "missing_option_id", str(trade.get("trade_id", "")), None,
                        "demo trade has no broker option id",
                    )
                )
            continue
        option_id = int(option_value)
        if option_id not in confirmed:
            issues.append(
                ReconciliationIssue(
                    "missing_confirmation", str(trade.get("trade_id", "")),
                    option_id, "no confirmed entry in the broker journal",
                )
            )
        status = str(trade.get("status", ""))
        if (
            option_id in confirmed
            and option_id not in settlements
            and (
                status in ("settled", "settled_unknown")
                or (mode == "live" and status == "open")
            )
        ):
            detail = (
                "run says settled; broker journal has no settlement"
                if status in ("settled", "settled_unknown")
                else "live order is still open/unsettled in the broker journal"
            )
            issues.append(
                ReconciliationIssue(
                    "missing_settlement", str(trade.get("trade_id", "")),
                    option_id, detail,
                )
            )
            continue
        if mode != "demo":
            continue
        broker = settlements.get(option_id)
        if broker is not None:
            broker_result = str(broker.get("result", "")).lower()
            if broker_result == "win":
                expected = "win"
            elif broker_result in ("loose", "lose", "lost"):
                expected = "loss"
            elif broker_result in ("draw", "equal", "tie"):
                expected = "draw"
            else:
                expected = broker_result
            if trade.get("outcome") not in (expected, "unknown"):
                issues.append(
                    ReconciliationIssue(
                        "outcome_mismatch", str(trade.get("trade_id", "")),
                        option_id,
                        f"run={trade.get('outcome')} broker={expected}",
                    )
                )
            try:
                broker_net = float(broker.get("net") or 0.0)
                run_net = float(trade.get("profit") or 0.0)
                if abs(broker_net - run_net) > 1e-6:
                    issues.append(
                        ReconciliationIssue(
                            "profit_mismatch", str(trade.get("trade_id", "")),
                            option_id, f"run={run_net:.4f} broker={broker_net:.4f}",
                        )
                    )
            except (TypeError, ValueError):
                pass
    return details, issues


def write_report(
    run_dir: Path | str,
    report: RunReport,
    *,
    markdown: bool = True,
    html_report: bool = True,
) -> Dict[str, str]:
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    paths: Dict[str, str] = {}
    json_path = run_dir / "report.json"
    json_path.write_text(
        json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    paths["json"] = str(json_path)
    if markdown:
        markdown_path = run_dir / "report.md"
        markdown_path.write_text(report.render_markdown(), encoding="utf-8")
        paths["markdown"] = str(markdown_path)
    if html_report:
        html_path = run_dir / "report.html"
        html_path.write_text(report.render_html(), encoding="utf-8")
        paths["html"] = str(html_path)
    return paths


__all__ = [
    "ReconciliationIssue",
    "RunReport",
    "build_report",
    "write_report",
]
