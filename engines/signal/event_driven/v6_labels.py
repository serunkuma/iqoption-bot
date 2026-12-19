"""V6 broker-primary label contract and calibrated tick-proxy resolver.

The contract is intentionally explicit because label construction is the target
definition for every downstream model and scorecard:

* Broker-settled outcomes are authoritative for executed trades:
  win -> ``+payout``, loss -> ``-1``, draw -> ``0`` net per unit stake.
* For untraded/hypothetical candidate events we build a **calibrated tick
  proxy**:
    - entry is the first tick at/after ``decision_timestamp + latency``
      (fallback: the candidate's entry price when no fresh tick exists);
    - expiry is ``decision_timestamp + expiry_seconds + latency`` and uses the
      first tick at/after that instant (within ``max_tick_gap_seconds``);
    - outcome is directional from the proxy entry to the expiry price, with
      exact ties as draws.
* The proxy latency is calibrated from broker confirmation behavior and must be
  accompanied by a tick-vs-broker fidelity report. Linked broker trades use the
  broker outcome as primary; the proxy is still recorded for monitoring.
"""

from __future__ import annotations

import bisect
import csv
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

LABEL_CONTRACT_VERSION = "v6.0.0"
EXPIRY_SECONDS = 60.0
PROXY_LATENCY_SECONDS = 0.3
PROXY_MAX_TICK_GAP_SECONDS = 2.0


def _norm(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isalnum()).upper()


def _finite_positive(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out) or out <= 0:
        return None
    return out


def normalize_broker_result(result: Any) -> Optional[str]:
    text = str(result or "").strip().lower()
    if text in ("win", "won"):
        return "win"
    if text in ("loose", "lose", "loss", "lost"):
        return "loss"
    if text in ("draw", "equal", "tie"):
        return "draw"
    return None


def broker_net_return(outcome: Optional[str], payout_rate: float) -> Optional[float]:
    if outcome == "win":
        return float(payout_rate)
    if outcome == "loss":
        return -1.0
    if outcome == "draw":
        return 0.0
    return None


def expected_value(probability: float, payout_rate: float) -> float:
    """EV per unit stake for a decisive win probability at ``payout_rate``."""

    p = float(probability)
    return p * float(payout_rate) - (1.0 - p)


def outcome_from_prices(
    direction_code: int, entry_price: float, exit_price: float
) -> Tuple[str, float]:
    delta = float(exit_price) - float(entry_price)
    if abs(delta) <= 1e-12:
        return "draw", delta
    side = int(direction_code)
    if side not in (1, -1):
        raise ValueError("direction_code must be +1 (CALL) or -1 (PUT)")
    return ("win" if side * delta > 0 else "loss"), delta


class TickStoreResolver:
    """Cached day-sorted tick lookup for the canonical tick store."""

    def __init__(
        self,
        tick_root: Path | str,
        *,
        max_tick_gap_seconds: float = PROXY_MAX_TICK_GAP_SECONDS,
    ) -> None:
        self.tick_root = Path(tick_root)
        self.max_gap = max(0.0, float(max_tick_gap_seconds))
        self._day_cache: Dict[Tuple[str, str], Optional[Tuple[List[float], List[float]]]] = {}
        self._asset_dirs: Dict[str, Optional[Path]] = {}
        self._indexed = False

    def _asset_dir(self, asset: str) -> Optional[Path]:
        if asset in self._asset_dirs:
            return self._asset_dirs[asset]
        if not self._indexed:
            self._indexed = True
            if self.tick_root.is_dir():
                for child in self.tick_root.iterdir():
                    if child.is_dir():
                        self._asset_dirs.setdefault(child.name, child)
        direct = self.tick_root / asset
        if direct.is_dir():
            self._asset_dirs[asset] = direct
            return direct
        target = _norm(asset)
        for name, path in list(self._asset_dirs.items()):
            if _norm(name) == target:
                self._asset_dirs[asset] = path
                return path
        self._asset_dirs[asset] = None
        return None

    def _load_day(
        self, asset: str, day: str
    ) -> Optional[Tuple[List[float], List[float]]]:
        key = (asset, day)
        if key in self._day_cache:
            return self._day_cache[key]
        directory = self._asset_dir(asset)
        path = directory / f"{day}.csv" if directory is not None else None
        if path is None or not path.is_file():
            self._day_cache[key] = None
            return None
        times: List[float] = []
        prices: List[float] = []
        try:
            with path.open("r", encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    try:
                        stamp = float(row["received_at_ms"]) / 1000.0
                        price = float(row["price"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if stamp > 0 and price > 0 and math.isfinite(price):
                        times.append(stamp)
                        prices.append(price)
        except OSError:
            self._day_cache[key] = None
            return None
        if not times:
            self._day_cache[key] = None
            return None
        order = sorted(range(len(times)), key=lambda i: times[i])
        result = ([times[i] for i in order], [prices[i] for i in order])
        self._day_cache[key] = result
        return result

    def price_at(
        self,
        asset: str,
        deadline: float,
        *,
        policy: str = "first_at_or_after",
        max_gap_seconds: Optional[float] = None,
    ) -> Tuple[Optional[float], Optional[float], str]:
        """Look up a tick price around ``deadline``.

        ``policy`` is ``first_at_or_after`` (default) or ``last_at_or_before``.
        Returns ``(price, tick_timestamp, status)``.
        """

        deadline = float(deadline)
        gap = self.max_gap if max_gap_seconds is None else float(max_gap_seconds)
        if deadline <= 0:
            return None, None, "missing"
        day = datetime.fromtimestamp(deadline, tz=timezone.utc).strftime("%Y-%m-%d")
        next_day = (
            datetime.fromtimestamp(deadline, tz=timezone.utc) + timedelta(days=1)
        ).strftime("%Y-%m-%d")
        candidates: List[Tuple[float, float, float]] = []
        for current in (day, next_day):
            segment = self._load_day(asset, current)
            if segment is None:
                continue
            times, prices = segment
            if policy == "first_at_or_after":
                index = bisect.bisect_left(times, deadline)
                if index >= len(times):
                    continue
                stamp = times[index]
                distance = stamp - deadline
                if distance <= gap:
                    candidates.append((distance, stamp, prices[index]))
            elif policy == "last_at_or_before":
                index = bisect.bisect_right(times, deadline) - 1
                if index < 0:
                    continue
                stamp = times[index]
                distance = deadline - stamp
                if distance <= gap:
                    candidates.append((distance, stamp, prices[index]))
            else:
                raise ValueError(
                    "policy must be 'first_at_or_after' or 'last_at_or_before'"
                )
        if policy == "last_at_or_before" and candidates:
            # Latest tick before deadline is deterministic; choose closest.
            pass
        if not candidates:
            return None, None, "missing"
        if policy == "first_at_or_after":
            distance, stamp, price = min(candidates, key=lambda item: item[0])
        else:
            # Pick the latest timestamp at/before deadline across day files.
            _, stamp, price = max(candidates, key=lambda item: item[1])
        return price, stamp, "tick_store"


@dataclass(frozen=True)
class LabelResolution:
    outcome: Optional[str]
    delta_price: Optional[float]
    label_price: Optional[float]
    label_timestamp: Optional[float]
    label_expiry: float
    entry_price: Optional[float]
    entry_timestamp: Optional[float]
    missing: bool
    method: str
    contract_version: str = LABEL_CONTRACT_VERSION


def resolve_proxy_label(
    resolver: Optional[TickStoreResolver],
    *,
    asset: str,
    timestamp: float,
    entry_price: float,
    direction_code: int,
    expiry_seconds: float = EXPIRY_SECONDS,
    latency_seconds: float = PROXY_LATENCY_SECONDS,
    max_tick_gap_seconds: float = PROXY_MAX_TICK_GAP_SECONDS,
    expiry_policy: str = "first_at_or_after",
) -> LabelResolution:
    """Resolve a calibrated tick-proxy label for one candidate arm."""

    ts = float(timestamp)
    expiry = ts + float(expiry_seconds) + float(latency_seconds)
    entry = float(entry_price)
    entry_stamp: Optional[float] = None
    method = "candidate_entry"
    if not math.isfinite(ts) or ts <= 0 or not math.isfinite(entry) or entry <= 0:
        return LabelResolution(
            None,
            None,
            None,
            None,
            expiry,
            None,
            None,
            True,
            "invalid_input",
        )
    if resolver is not None and latency_seconds > 0:
        proxy_entry, entry_stamp, status = resolver.price_at(
            asset,
            ts + float(latency_seconds),
            policy="first_at_or_after",
            max_gap_seconds=max_tick_gap_seconds,
        )
        if proxy_entry is not None:
            entry = float(proxy_entry)
            method = "latency_adjusted_tick_entry"
        else:
            entry_stamp = None
    exit_price, exit_stamp, _ = (
        resolver.price_at(
            asset,
            expiry,
            policy=expiry_policy,
            max_gap_seconds=max_tick_gap_seconds,
        )
        if resolver is not None
        else (None, None, "missing")
    )
    if exit_price is None or exit_stamp is None:
        return LabelResolution(
            None,
            None,
            None,
            None,
            expiry,
            entry,
            entry_stamp,
            True,
            "missing_tick",
        )
    outcome, delta = outcome_from_prices(int(direction_code), entry, float(exit_price))
    return LabelResolution(
        outcome=outcome,
        delta_price=delta,
        label_price=float(exit_price),
        label_timestamp=float(exit_stamp),
        label_expiry=expiry,
        entry_price=entry,
        entry_timestamp=entry_stamp,
        missing=False,
        method=f"{method}+{expiry_policy}",
    )


def fidelity_matrix(
    pairs: Iterable[Tuple[Optional[str], Optional[str]]]
) -> Dict[str, Any]:
    """Confusion matrix for proxy-vs-broker outcomes."""

    matrix: Dict[str, Dict[str, int]] = {
        "win": {"win": 0, "loss": 0, "draw": 0},
        "loss": {"win": 0, "loss": 0, "draw": 0},
        "draw": {"win": 0, "loss": 0, "draw": 0},
    }
    compared = matched = 0
    for proxy, broker in pairs:
        if proxy not in matrix or broker not in ("win", "loss", "draw"):
            continue
        compared += 1
        matrix[proxy][broker] += 1
        if proxy == broker:
            matched += 1
    mismatch = compared - matched
    return {
        "compared": compared,
        "matched": matched,
        "mismatched": mismatch,
        "mismatch_rate": round(mismatch / compared, 6) if compared else None,
        "matrix": matrix,
    }


def evaluate_label_fidelity(
    traded_links: Sequence[Mapping[str, Any]],
    resolver: Optional[TickStoreResolver],
    *,
    latency_seconds: float = PROXY_LATENCY_SECONDS,
    max_tick_gap_seconds: float = PROXY_MAX_TICK_GAP_SECONDS,
) -> Dict[str, Any]:
    """Evaluate tick-proxy vs broker outcomes on linked closed trades.

    Each link must carry asset, timestamp, entry_price, direction_code and
    broker_outcome. Optional broker_entry_price/broker_expiry can be used to
    measure the oracle-style upper bound on fidelity.
    """

    variants: Dict[str, List[Tuple[Optional[str], Optional[str]]]] = {
        "latency_proxy": [],
        "decision_entry_broker_expiry": [],
        "broker_entry_broker_expiry": [],
    }
    differences: List[float] = []
    for link in traded_links:
        broker = normalize_broker_result(link.get("broker_outcome"))
        if broker is None:
            continue
        asset = str(link.get("asset") or "")
        ts = float(link.get("timestamp") or 0.0)
        entry = float(link.get("entry_price") or 0.0)
        side = int(link.get("direction_code") or 0)
        if side not in (1, -1) or ts <= 0 or entry <= 0:
            continue
        proxy = resolve_proxy_label(
            resolver,
            asset=asset,
            timestamp=ts,
            entry_price=entry,
            direction_code=side,
            latency_seconds=latency_seconds,
            max_tick_gap_seconds=max_tick_gap_seconds,
        )
        variants["latency_proxy"].append((proxy.outcome, broker))
        if proxy.entry_price is not None and math.isfinite(proxy.entry_price):
            differences.append(float(proxy.entry_price) - entry)
        # Oracle-style diagnostic variants using broker clock/prices.
        broker_expiry = link.get("broker_expiry")
        broker_entry = link.get("broker_entry_price")
        if resolver is not None and isinstance(broker_expiry, (int, float)):
            exit_p, _, _ = resolver.price_at(
                asset,
                float(broker_expiry),
                policy="first_at_or_after",
                max_gap_seconds=max_tick_gap_seconds,
            )
            if exit_p is not None:
                out_de = outcome_from_prices(side, entry, float(exit_p))[0]
                variants["decision_entry_broker_expiry"].append((out_de, broker))
                if isinstance(broker_entry, (int, float)) and float(broker_entry) > 0:
                    out_be = outcome_from_prices(side, float(broker_entry), float(exit_p))[0]
                    variants["broker_entry_broker_expiry"].append((out_be, broker))
    report = {
        "contract_version": LABEL_CONTRACT_VERSION,
        "latency_seconds": float(latency_seconds),
        "max_tick_gap_seconds": float(max_tick_gap_seconds),
        "entry_price_difference": {
            "n": len(differences),
            "mean": round(sum(differences) / len(differences), 8) if differences else None,
            "median": (
                round(sorted(differences)[len(differences) // 2], 8)
                if differences
                else None
            ),
        },
        "variants": {
            name: fidelity_matrix(pairs) for name, pairs in variants.items()
        },
    }
    primary = report["variants"]["latency_proxy"]
    report["proxy_mismatch_rate"] = primary["mismatch_rate"]
    report["proxy_comparisons"] = primary["compared"]
    return report


__all__ = [
    "EXPIRY_SECONDS",
    "LABEL_CONTRACT_VERSION",
    "LabelResolution",
    "PROXY_LATENCY_SECONDS",
    "PROXY_MAX_TICK_GAP_SECONDS",
    "TickStoreResolver",
    "broker_net_return",
    "evaluate_label_fidelity",
    "expected_value",
    "fidelity_matrix",
    "normalize_broker_result",
    "outcome_from_prices",
    "resolve_proxy_label",
]
