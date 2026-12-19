"""V4 price-only asset-specific playbook and scorecard.

This module implements the price-only v4 research path requested after the
asset-neutral v3 bundle failed live validation:

* 5-second price bars from canonical synthetic candles or live tick buckets;
* causal price-only features (returns, RSI, EMA stretch, z-score, ATR);
* asset-specific setup families evaluated with exact 60-second Blitz timing
  (signal at bar close, proxy entry after a configurable latency, expiry 60 s
  later, first tick at/after each instant within a gap cap);
* deterministic scorecard scoring, probability calibration from discovery only,
  EV admission bands, cooldowns, quiet-period freshness, and fail-closed
  out-of-trade reasons;
* frozen bundle build/verify/explain/simulation helpers.

Nothing here activates live, manual, or trained runtime trading. A bundle is
only production-ready when every validation gate in the manifest passes;
otherwise scoring denies admission when ``require_production_evidence=True``.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .v6_labels import (
    EXPIRY_SECONDS,
    PROXY_LATENCY_SECONDS,
    PROXY_MAX_TICK_GAP_SECONDS,
    expected_value,
)
from .v6_tick_replay import (
    LIVE_PROVENANCE,
    SYNTHETIC_PROVENANCE,
    load_source_series,
    resolve_history_name,
)

PLAYBOOK_V4_SCHEMA_VERSION = "4.0.0"
SCORECARD_V4_SCHEMA_VERSION = "4.0.0"
BANDS_V4_SCHEMA_VERSION = "4.0.0"
PRICE_FEATURE_SCHEMA_VERSION = "v4.0.0-price5s"
PRICE_LABEL_CONTRACT_VERSION = "v4.0.0-5s-60s-blitz"
BUNDLE_ID = "iq-price-playbook-v4"
SCORECARD_ID = "iq-price-scorecard-v4"
SIGNAL_GENERATION = "v4-price"
TOOL_VERSION = "v4-build-1"

DEFAULT_BUNDLE_DIR = "config/playbooks/v4"
DEFAULT_REPORT_DIR = "data/analysis/v6"
DEFAULT_ASSET = "AXY"
DEFAULT_DISCOVERY_END_DAY = "2026-12-14"
DEFAULT_SYNTH_VALIDATION_DAYS = ("2026-12-15", "2026-12-16")
DEFAULT_FEATURE = "ret_24"
DEFAULT_THRESHOLD_QUANTILE = 0.98
DEFAULT_QUIET_SECONDS = 300.0
DEFAULT_COOLDOWN_SECONDS = 300.0
DEFAULT_BAR_SECONDS = 5.0
DEFAULT_SEARCH_FAMILY_SIZE = 9860
DEFAULT_BOOTSTRAP_REPS = 1000
DEFAULT_BOOTSTRAP_BLOCK_SECONDS = 1800.0

#: Default price-only AXY setup families. Thresholds are always derived from
#: synthetic discovery bars at build time; these specs declare the hypothesis,
#: direction, family id, and family-local scorecard axes only.
DEFAULT_FAMILY_SPECS: Tuple[Dict[str, Any], ...] = (
    {
        "family_id": "v4-axy-fresh-overbought-fade",
        "feature": "ret_24",
        "operator": ">=",
        "side": "PUT",
        "quantile": 0.98,
        "description": (
            "Fresh short-term overbought spike (2-minute return at discovery q=.98) "
            "after at least five minutes without an overbought bar; take PUT for 60s."
        ),
        "axes": (
            {"axis": "overextension", "feature": "ret_24", "direction": "high", "max_points": 2},
            {"axis": "momentum_stretch", "feature": "rsi_72", "direction": "high", "max_points": 1},
        ),
    },
    {
        "family_id": "v4-axy-fast-overbought-fade",
        "feature": "ret_12",
        "operator": ">=",
        "side": "PUT",
        "quantile": 0.99,
        "description": (
            "Fresh very fast overbought spike (1-minute return at discovery q=.99) "
            "after a five-minute quiet window; take PUT for 60s."
        ),
        "axes": (
            {"axis": "overextension", "feature": "ret_12", "direction": "high", "max_points": 2},
            {"axis": "momentum_stretch", "feature": "rsi_72", "direction": "high", "max_points": 1},
        ),
    },
    {
        "family_id": "v4-axy-ema-overbought-fade",
        "feature": "ema_diff_12_72",
        "operator": ">=",
        "side": "PUT",
        "quantile": 0.98,
        "description": (
            "Fresh EMA(12)-vs-EMA(72) overextension at discovery q=.98 after a quiet "
            "window; take PUT for 60s."
        ),
        "axes": (
            {"axis": "overextension", "feature": "ema_diff_12_72", "direction": "high", "max_points": 2},
            {"axis": "momentum_stretch", "feature": "rsi_72", "direction": "high", "max_points": 1},
        ),
    },
    {
        "family_id": "v4-axy-rsi-overbought-fade",
        "feature": "rsi_72",
        "operator": ">=",
        "side": "PUT",
        "quantile": 0.98,
        "description": (
            "Fresh RSI(72) overbought extreme at discovery q=.98 after a quiet window; "
            "take PUT for 60s."
        ),
        "axes": (
            {"axis": "overextension", "feature": "rsi_72", "direction": "high", "max_points": 2},
            {"axis": "momentum_stretch", "feature": "ema_diff_12_72", "direction": "high", "max_points": 1},
        ),
    },
    {
        "family_id": "v4-axy-ema-oversold-bounce",
        "feature": "ema_diff_12_72",
        "operator": "<=",
        "side": "CALL",
        "quantile": 0.98,
        "description": (
            "Fresh EMA(12)-vs-EMA(72) downside stretch at discovery lower q=.02 after "
            "a quiet window; take CALL for 60s."
        ),
        "axes": (
            {"axis": "overextension", "feature": "ema_diff_12_72", "direction": "low", "max_points": 2},
            {"axis": "momentum_stretch", "feature": "rsi_72", "direction": "low", "max_points": 1},
        ),
    },
    {
        "family_id": "v4-axy-rsi-oversold-bounce",
        "feature": "rsi_72",
        "operator": "<=",
        "side": "CALL",
        "quantile": 0.99,
        "description": (
            "Fresh RSI(72) oversold extreme at discovery lower q=.01 after a quiet "
            "window; take CALL for 60s."
        ),
        "axes": (
            {"axis": "overextension", "feature": "rsi_72", "direction": "low", "max_points": 2},
            {"axis": "momentum_stretch", "feature": "ema_diff_12_72", "direction": "low", "max_points": 1},
        ),
    },
)


def _family_axes(
    setup_feature: str,
    direction: str,
    *,
    second_feature: str = "rsi_72",
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    second = second_feature if setup_feature != second_feature else "ema_diff_12_72"
    return (
        {
            "axis": "overextension",
            "feature": setup_feature,
            "direction": direction,
            "max_points": 2,
        },
        {
            "axis": "momentum_stretch",
            "feature": second,
            "direction": direction,
            "max_points": 1,
        },
    )


def _supplemental_family(
    family_id: str,
    feature: str,
    operator: str,
    side: str,
    quantile: float,
    description: str,
) -> Dict[str, Any]:
    direction = "low" if operator.startswith("<") else "high"
    return {
        "family_id": family_id,
        "feature": feature,
        "operator": operator,
        "side": side,
        "quantile": quantile,
        "description": description,
        "axes": _family_axes(feature, direction),
    }


#: Extra research watch templates for assets where the six base AXY templates
#: produced no watch family. Selected from the retrospective 580-rule-per-asset
#: price-only scan (see data/analysis/v6/v4_research_scan_all17.json); all
#: thresholds and calibration are still fit on discovery only and every family
#: remains demo-watch/research-only with production_ready=false.
SUPPLEMENTAL_FAMILY_SPECS: Dict[str, Tuple[Dict[str, Any], ...]] = {
    "SOLUSD_OTC": (
        _supplemental_family(
            "v4-solusd_otc-ema-breakout-call",
            "ema_diff_12_72",
            ">=",
            "CALL",
            0.95,
            "Fresh EMA(12)-vs-EMA(72) upside stretch; momentum CALL for 60s.",
        ),
        _supplemental_family(
            "v4-solusd_otc-ret48-breakout-call",
            "ret_48",
            ">=",
            "CALL",
            0.98,
            "Fresh 4-minute upside breakout; momentum CALL for 60s.",
        ),
        _supplemental_family(
            "v4-solusd_otc-ret180-breakout-call",
            "ret_180",
            ">=",
            "CALL",
            0.97,
            "Fresh 15-minute upside breakout; momentum CALL for 60s.",
        ),
        _supplemental_family(
            "v4-solusd_otc-ret48-breakdown-put",
            "ret_48",
            "<=",
            "PUT",
            0.99,
            "Fresh 4-minute downside breakdown; momentum PUT for 60s.",
        ),
    ),
    "TRON_OTC": (
        _supplemental_family(
            "v4-tron_otc-ret48-oversold-bounce",
            "ret_48",
            "<=",
            "CALL",
            0.99,
            "Fresh 4-minute oversold drop; bounce CALL for 60s.",
        ),
    ),
    "HK33_N": (
        _supplemental_family(
            "v4-hk33_n-rsi36-breakdown-put",
            "rsi_36",
            "<=",
            "PUT",
            0.95,
            "Fresh RSI(36) downside weakness; momentum PUT for 60s.",
        ),
        _supplemental_family(
            "v4-hk33_n-rsi72-breakdown-put",
            "rsi_72",
            "<=",
            "PUT",
            0.90,
            "Fresh RSI(72) downside weakness; momentum PUT for 60s.",
        ),
        _supplemental_family(
            "v4-hk33_n-ret36-breakdown-put",
            "ret_36",
            "<=",
            "PUT",
            0.90,
            "Fresh 3-minute downside move; momentum PUT for 60s.",
        ),
        _supplemental_family(
            "v4-hk33_n-ret48-overbought-fade",
            "ret_48",
            ">=",
            "PUT",
            0.90,
            "Fresh 4-minute upside move; overbought fade PUT for 60s.",
        ),
    ),
    "COFFEE_OTC": (
        _supplemental_family(
            "v4-coffee_otc-ret36-breakdown-put",
            "ret_36",
            "<=",
            "PUT",
            0.99,
            "Fresh 3-minute downside breakdown; momentum PUT for 60s.",
        ),
        _supplemental_family(
            "v4-coffee_otc-ret120-breakout-call",
            "ret_120",
            ">=",
            "CALL",
            0.97,
            "Fresh 10-minute upside breakout; momentum CALL for 60s.",
        ),
        _supplemental_family(
            "v4-coffee_otc-ret2-oversold-bounce",
            "ret_2",
            "<=",
            "CALL",
            0.90,
            "Short 10-second downside move; bounce CALL for 60s.",
        ),
        _supplemental_family(
            "v4-coffee_otc-ret288-overbought-fade",
            "ret_288",
            ">=",
            "PUT",
            0.97,
            "Fresh 24-minute upside stretch; overbought fade PUT for 60s.",
        ),
    ),
    "EU50_N": (
        _supplemental_family(
            "v4-eu50_n-zclose36-overbought-fade",
            "zclose_36",
            ">=",
            "PUT",
            0.90,
            "Close stretched above its 3-minute mean; overbought fade PUT for 60s.",
        ),
        _supplemental_family(
            "v4-eu50_n-rsi36-breakdown-put",
            "rsi_36",
            "<=",
            "PUT",
            0.90,
            "Fresh RSI(36) downside weakness; momentum PUT for 60s.",
        ),
        _supplemental_family(
            "v4-eu50_n-vol24-breakdown-put",
            "vol_24",
            "<=",
            "PUT",
            0.90,
            "Compressed 2-minute realized volatility; downside drift PUT for 60s.",
        ),
        _supplemental_family(
            "v4-eu50_n-zclose288-breakout-call",
            "zclose_288",
            ">=",
            "CALL",
            0.95,
            "Close stretched above its 24-minute mean; momentum CALL for 60s.",
        ),
    ),
    "GER30_N": (
        _supplemental_family(
            "v4-ger30_n-ret48-overbought-fade",
            "ret_48",
            ">=",
            "PUT",
            0.95,
            "Fresh 4-minute upside move; overbought fade PUT for 60s.",
        ),
        _supplemental_family(
            "v4-ger30_n-ret96-overbought-fade",
            "ret_96",
            ">=",
            "PUT",
            0.95,
            "Fresh 8-minute upside move; overbought fade PUT for 60s.",
        ),
        _supplemental_family(
            "v4-ger30_n-ret120-breakdown-put",
            "ret_120",
            "<=",
            "PUT",
            0.95,
            "Fresh 10-minute downside breakdown; momentum PUT for 60s.",
        ),
        _supplemental_family(
            "v4-ger30_n-ret288-breakdown-put",
            "ret_288",
            "<=",
            "PUT",
            0.90,
            "Fresh 24-minute downside breakdown; momentum PUT for 60s.",
        ),
    ),
    "BTCUSD_op": (
        _supplemental_family(
            "v4-btcusd_op-ret12-overbought-fade",
            "ret_12",
            ">=",
            "PUT",
            0.90,
            "Fresh 1-minute upside spike; overbought fade PUT for 60s.",
        ),
        _supplemental_family(
            "v4-btcusd_op-ema-stretch-bounce",
            "ema_diff_12_72",
            "<=",
            "CALL",
            0.90,
            "EMA(12)-vs-EMA(72) downside stretch; oversold bounce CALL for 60s.",
        ),
        _supplemental_family(
            "v4-btcusd_op-zclose36-overbought-fade",
            "zclose_36",
            ">=",
            "PUT",
            0.90,
            "Close stretched above its 3-minute mean; overbought fade PUT for 60s.",
        ),
        _supplemental_family(
            "v4-btcusd_op-vol24-breakout-call",
            "vol_24",
            ">=",
            "CALL",
            0.97,
            "Expanding 2-minute realized volatility; breakout CALL for 60s.",
        ),
    ),
}


def family_specs_for_asset(asset: str) -> List[Dict[str, Any]]:
    """Return the deterministic family hypothesis list for one catalog asset."""

    symbol = str(asset)
    specs: List[Dict[str, Any]] = []
    for template in DEFAULT_FAMILY_SPECS:
        item = dict(template)
        base_id = str(template["family_id"])
        suffix = base_id.split("-", 2)[2] if base_id.startswith("v4-") else base_id
        item["family_id"] = f"v4-{symbol.lower()}-{suffix}"
        item["asset"] = symbol
        specs.append(item)
    for template in SUPPLEMENTAL_FAMILY_SPECS.get(symbol, ()):
        item = dict(template)
        item["asset"] = symbol
        specs.append(item)
    return specs

DEFAULT_EV_BANDS = (
    {
        "id": "ev_negative",
        "min_expected_value": -1.0,
        "admission": "deny",
        "cap": 1.0,
        "description": "Negative or unverified EV; stay out.",
    },
    {
        "id": "ev_positive_low",
        "min_expected_value": 0.0,
        "admission": "allow",
        "cap": 1.0,
        "description": "EV at or above payout breakeven; fixed base stake only.",
    },
    {
        "id": "ev_positive_mid",
        "min_expected_value": 0.05,
        "admission": "allow",
        "cap": 1.25,
        "description": "Positive EV with moderate margin; capped sizing allowed later.",
    },
    {
        "id": "ev_positive_high",
        "min_expected_value": 0.10,
        "admission": "allow",
        "cap": 1.5,
        "description": "Strong positive EV margin; capped sizing allowed later.",
    },
)

PRICE_FEATURE_NAMES: Tuple[str, ...] = (
    "ret_2",
    "ret_3",
    "ret_6",
    "ret_12",
    "ret_24",
    "ret_36",
    "ret_48",
    "ret_60",
    "ret_72",
    "ret_96",
    "ret_120",
    "ret_144",
    "ret_180",
    "ret_288",
    "vol_12",
    "vol_24",
    "vol_36",
    "vol_72",
    "mom_v72",
    "rsi_12",
    "rsi_36",
    "rsi_72",
    "zclose_36",
    "zclose_72",
    "zclose_288",
    "ema_diff_12_72",
    "atr_12",
    "atr_36",
    "atr_72",
)

NO_TRADE_POLICY: Dict[str, Any] = {
    "default": "deny",
    "reasons": [
        "bundle_not_production_ready",
        "family_missing_or_excluded",
        "setup_not_met",
        "not_fresh_extreme",
        "cooldown_active",
        "schedule_closed_or_preclose",
        "missing_feature_or_calibration",
        "ev_band_deny",
        "missing_or_stale_tick",
    ],
    "note": (
        "Stay out unless the asset layer setup is present, the extreme is fresh, "
        "cooldown is clear, the schedule allows entry, calibration/EV bands "
        "admit, and (for production mode) the bundle and family carry positive "
        "holdout evidence."
    ),
}


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _finite(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _round(value: Optional[float], digits: int = 8) -> Optional[float]:
    if value is None:
        return None
    number = float(value)
    return round(number, digits) if math.isfinite(number) else None


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, Path)):
        return str(value)
    return value


def _is_watch(family: Mapping[str, Any]) -> bool:
    return str(family.get("status") or "") in ("production", "watch")


# ---------------------------------------------------------------------------
# Price bars, features, and ticks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BlitzPolicy:
    expiry_seconds: float = EXPIRY_SECONDS
    latency_seconds: float = PROXY_LATENCY_SECONDS
    max_tick_gap_seconds: float = PROXY_MAX_TICK_GAP_SECONDS
    bar_seconds: float = DEFAULT_BAR_SECONDS

    def to_dict(self) -> Dict[str, float]:
        return {
            "expiry_seconds": float(self.expiry_seconds),
            "latency_seconds": float(self.latency_seconds),
            "max_tick_gap_seconds": float(self.max_tick_gap_seconds),
            "bar_seconds": float(self.bar_seconds),
        }


@dataclass
class PriceSeries:
    asset: str
    provenance: str
    ts: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    session_day: np.ndarray
    features: Dict[str, np.ndarray]

    def __len__(self) -> int:
        return int(len(self.ts))


@dataclass
class AssetReplayData:
    asset: str
    synthetic: PriceSeries
    live: PriceSeries
    synthetic_ticks: Tuple[np.ndarray, np.ndarray]
    live_ticks: Tuple[np.ndarray, np.ndarray]


def _session_days(ts: np.ndarray) -> np.ndarray:
    return np.array(
        [datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%d") for value in ts],
        dtype=object,
    )


def _contiguous_run(ts: np.ndarray, step: float = 5.0) -> np.ndarray:
    n = len(ts)
    if n == 0:
        return np.zeros(0, dtype=np.int64)
    good = np.r_[False, np.abs(np.diff(ts) - float(step)) <= 1e-6]
    run = np.ones(n, dtype=np.int64)
    current = 1
    for index in range(1, n):
        if good[index]:
            current += 1
        else:
            current = 1
        run[index] = current
    return run


def _rolling_sum_contig(
    values: np.ndarray, window: int, run: np.ndarray
) -> np.ndarray:
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < window or window <= 0:
        return out
    finite = np.isfinite(values)
    clean = np.where(finite, values, 0.0)
    cs = np.r_[0.0, np.cumsum(clean, dtype=np.float64)]
    cf = np.r_[0, np.cumsum(finite.astype(np.int64))]
    sums = cs[window:] - cs[:-window]
    counts = cf[window:] - cf[:-window]
    ok = (run[window - 1 :] >= window) & (counts >= window)
    out[window - 1 :] = np.where(ok, sums / float(window), np.nan)
    return out


def _rolling_std_contig(
    values: np.ndarray, window: int, run: np.ndarray
) -> np.ndarray:
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < window or window <= 0:
        return out
    finite = np.isfinite(values)
    clean = np.where(finite, values, 0.0)
    cs = np.r_[0.0, np.cumsum(clean, dtype=np.float64)]
    cq = np.r_[0.0, np.cumsum(clean * clean, dtype=np.float64)]
    cf = np.r_[0, np.cumsum(finite.astype(np.int64))]
    sums = cs[window:] - cs[:-window]
    sq = cq[window:] - cq[:-window]
    counts = cf[window:] - cf[:-window]
    ok = (run[window - 1 :] >= window) & (counts >= window)
    mean = sums / float(window)
    var = np.maximum(sq / float(window) - mean * mean, 0.0)
    out[window - 1 :] = np.where(ok, np.sqrt(var), np.nan)
    return out


def compute_price_features(
    ts: Sequence[float],
    open_: Sequence[float],
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    *,
    bar_seconds: float = DEFAULT_BAR_SECONDS,
) -> Dict[str, np.ndarray]:
    """Build causal price-only features from sorted 5-second bars.

    A feature at bar ``i`` uses only bars ``<= i``. Returns/rolling windows
    require exact contiguous bar spacing; windows crossing a data gap are NaN
    rather than silently treating non-adjacent bars as adjacent.
    """

    ts_arr = np.asarray(ts, dtype=np.float64)
    open_arr = np.asarray(open_, dtype=np.float64)
    high_arr = np.asarray(high, dtype=np.float64)
    low_arr = np.asarray(low, dtype=np.float64)
    close_arr = np.asarray(close, dtype=np.float64)
    n = len(ts_arr)
    features: Dict[str, np.ndarray] = {}
    if n == 0:
        return {name: np.zeros(0, dtype=np.float64) for name in PRICE_FEATURE_NAMES}

    run = _contiguous_run(ts_arr, bar_seconds)

    for k in (2, 3, 6, 12, 24, 36, 48, 60, 72, 96, 120, 144, 180, 288):
        values = np.full(n, np.nan, dtype=np.float64)
        if n > k:
            good = np.abs((ts_arr[k:] - ts_arr[:-k]) - float(bar_seconds) * k) <= 1e-6
            tmp = np.full(n - k, np.nan, dtype=np.float64)
            tmp[good] = close_arr[k:][good] / close_arr[:-k][good] - 1.0
            values[k:] = tmp
        features[f"ret_{k}"] = values

    r1 = np.full(n, np.nan, dtype=np.float64)
    if n > 1:
        consecutive = np.abs(np.diff(ts_arr) - float(bar_seconds)) <= 1e-6
        r1[1:] = np.where(consecutive, close_arr[1:] / close_arr[:-1] - 1.0, np.nan)

    for w in (12, 24, 36, 72):
        features[f"vol_{w}"] = _rolling_std_contig(r1, w, run) * 1e4

    if "ret_72" in features and "vol_72" in features:
        denom = np.maximum(features["vol_72"] * math.sqrt(72.0), 1e-12)
        features["mom_v72"] = features["ret_72"] / denom
    else:
        features["mom_v72"] = np.full(n, np.nan, dtype=np.float64)

    delta = np.full(n, np.nan, dtype=np.float64)
    if n > 1:
        consecutive = np.abs(np.diff(ts_arr) - float(bar_seconds)) <= 1e-6
        delta[1:] = np.where(consecutive, np.diff(close_arr), np.nan)
    up = np.where(np.isfinite(delta) & (delta > 0), delta, np.where(np.isfinite(delta), 0.0, np.nan))
    down = np.where(np.isfinite(delta) & (delta < 0), -delta, np.where(np.isfinite(delta), 0.0, np.nan))
    for w in (12, 36, 72):
        avg_up = _rolling_sum_contig(up, w, run) / float(w)
        avg_dn = _rolling_sum_contig(down, w, run) / float(w)
        total = avg_up + avg_dn
        denom = np.maximum(total, 1e-12)
        features[f"rsi_{w}"] = np.where(
            np.isfinite(total) & (total > 1e-12),
            100.0 * avg_up / denom,
            np.where(np.isfinite(total), 50.0, np.nan),
        )

    for w in (36, 72, 288):
        mean = _rolling_sum_contig(close_arr, w, run)
        std = _rolling_std_contig(close_arr, w, run)
        features[f"zclose_{w}"] = (close_arr - mean) / np.maximum(std, 1e-12)

    previous_close = np.r_[close_arr[0], close_arr[:-1]]
    true_range = np.maximum.reduce(
        [
            high_arr - low_arr,
            np.abs(high_arr - previous_close),
            np.abs(low_arr - previous_close),
        ]
    )
    for w in (12, 36, 72):
        features[f"atr_{w}"] = _rolling_sum_contig(true_range, w, run) / float(w)

    def _ema(span: int) -> np.ndarray:
        alpha = 2.0 / (float(span) + 1.0)
        out = np.empty(n, dtype=np.float64)
        out[0] = close_arr[0]
        for index in range(1, n):
            out[index] = alpha * close_arr[index] + (1.0 - alpha) * out[index - 1]
        return out

    ema_fast = _ema(12)
    ema_slow = _ema(72)
    atr72 = features["atr_72"]
    features["ema_diff_12_72"] = (ema_fast - ema_slow) / np.maximum(atr72, 1e-12)

    return {name: features.get(name, np.full(n, np.nan, dtype=np.float64)) for name in PRICE_FEATURE_NAMES}


def _parse_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _read_history_candles(history_root: Path, symbol: str) -> Tuple[np.ndarray, ...]:
    history_name = resolve_history_name(symbol, history_root)
    if history_name is None:
        raise FileNotFoundError(f"no history directory for {symbol} under {history_root}")
    path = history_root / history_name / "candles-5s.csv"
    if not path.is_file():
        raise FileNotFoundError(f"missing candle history: {path}")
    rows: List[Tuple[float, float, float, float, float, float]] = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            stamp = _parse_float(row.get("start"))
            if stamp is None:
                continue
            open_ = _parse_float(row.get("open"))
            high = _parse_float(row.get("high"))
            low = _parse_float(row.get("low"))
            close = _parse_float(row.get("close"))
            volume = _parse_float(row.get("volume")) or 0.0
            if None in (open_, high, low, close):
                continue
            rows.append((stamp, open_, high, low, close, volume))
    if not rows:
        raise ValueError(f"empty candle history: {path}")
    rows.sort(key=lambda item: item[0])
    deduped: List[Tuple[float, float, float, float, float, float]] = []
    last_ts = None
    for row in rows:
        if last_ts is not None and abs(row[0] - last_ts) <= 1e-9:
            continue
        deduped.append(row)
        last_ts = row[0]
    arr = np.asarray(deduped, dtype=np.float64)
    return arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4], arr[:, 5]


def load_ticks(
    tick_root: Path | str,
    history_root: Path | str,
    symbol: str,
    provenance: str,
) -> Tuple[np.ndarray, np.ndarray]:
    times, prices, _meta = load_source_series(
        Path(tick_root), Path(history_root), symbol, provenance
    )
    return (
        np.frombuffer(times, dtype=np.float64).copy(),
        np.frombuffer(prices, dtype=np.float64).copy(),
    )


def _bars_from_live_ticks(
    times: np.ndarray, prices: np.ndarray, bar_seconds: float
) -> Tuple[np.ndarray, ...]:
    if len(times) == 0:
        return (
            np.zeros(0),
            np.zeros(0),
            np.zeros(0),
            np.zeros(0),
            np.zeros(0),
            np.zeros(0),
        )
    order = np.argsort(times, kind="stable")
    times = times[order]
    prices = prices[order]
    buckets = np.floor(times / float(bar_seconds)) * float(bar_seconds)
    starts = np.flatnonzero(np.r_[True, buckets[1:] != buckets[:-1]])
    ends = np.r_[starts[1:], len(times)]
    bar_ts = buckets[starts]
    opened = prices[starts]
    closed = prices[ends - 1]
    high = np.maximum.reduceat(prices, starts)
    low = np.minimum.reduceat(prices, starts)
    volume = (ends - starts).astype(np.float64)
    # Keep only bars that were complete by the last observed tick.
    last_tick = float(times[-1])
    complete = (bar_ts + float(bar_seconds)) <= last_tick + 1e-9
    return (
        bar_ts[complete],
        opened[complete],
        high[complete],
        low[complete],
        closed[complete],
        volume[complete],
    )


def load_price_series(
    symbol: str,
    provenance: str,
    *,
    tick_root: Path | str = "data/ticks",
    history_root: Path | str = "data/history/assets",
    ticks: Optional[Tuple[np.ndarray, np.ndarray]] = None,
    bar_seconds: float = DEFAULT_BAR_SECONDS,
) -> PriceSeries:
    if provenance == SYNTHETIC_PROVENANCE:
        ts, open_, high, low, close, volume = _read_history_candles(
            Path(history_root), symbol
        )
    elif provenance == LIVE_PROVENANCE:
        if ticks is None:
            ticks = load_ticks(tick_root, history_root, symbol, LIVE_PROVENANCE)
        ts, open_, high, low, close, volume = _bars_from_live_ticks(
            ticks[0], ticks[1], bar_seconds
        )
    else:
        raise ValueError(f"unknown provenance: {provenance}")
    features = compute_price_features(
        ts, open_, high, low, close, bar_seconds=bar_seconds
    )
    return PriceSeries(
        asset=symbol,
        provenance=provenance,
        ts=np.asarray(ts, dtype=np.float64),
        open=np.asarray(open_, dtype=np.float64),
        high=np.asarray(high, dtype=np.float64),
        low=np.asarray(low, dtype=np.float64),
        close=np.asarray(close, dtype=np.float64),
        volume=np.asarray(volume, dtype=np.float64),
        session_day=_session_days(np.asarray(ts, dtype=np.float64)),
        features=features,
    )


def load_asset_replay_data(
    symbol: str,
    *,
    tick_root: Path | str = "data/ticks",
    history_root: Path | str = "data/history/assets",
    bar_seconds: float = DEFAULT_BAR_SECONDS,
) -> AssetReplayData:
    synthetic_ticks = load_ticks(tick_root, history_root, symbol, SYNTHETIC_PROVENANCE)
    live_ticks = load_ticks(tick_root, history_root, symbol, LIVE_PROVENANCE)
    synthetic = load_price_series(
        symbol,
        SYNTHETIC_PROVENANCE,
        tick_root=tick_root,
        history_root=history_root,
        ticks=synthetic_ticks,
        bar_seconds=bar_seconds,
    )
    live = load_price_series(
        symbol,
        LIVE_PROVENANCE,
        tick_root=tick_root,
        history_root=history_root,
        ticks=live_ticks,
        bar_seconds=bar_seconds,
    )
    return AssetReplayData(
        asset=symbol,
        synthetic=synthetic,
        live=live,
        synthetic_ticks=synthetic_ticks,
        live_ticks=live_ticks,
    )


def feature_row(series: PriceSeries, index: int) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {}
    for name in PRICE_FEATURE_NAMES:
        values = series.features.get(name)
        if values is None or index < 0 or index >= len(values):
            out[name] = None
            continue
        value = float(values[index])
        out[name] = round(value, 12) if math.isfinite(value) else None
    return out


# ---------------------------------------------------------------------------
# Scorecard, bands, and candidate evaluation
# ---------------------------------------------------------------------------


def _setup_matches(setup: Mapping[str, Any], features: Mapping[str, Any]) -> Optional[float]:
    feature = str(setup.get("feature") or "")
    value = _finite(features.get(feature))
    if value is None:
        return None
    threshold = _finite(setup.get("threshold"))
    if threshold is None:
        return None
    operator = str(setup.get("operator") or ">=")
    if operator == ">=":
        ok = value >= threshold
    elif operator == ">":
        ok = value > threshold
    elif operator == "<=":
        ok = value <= threshold
    elif operator == "<":
        ok = value < threshold
    else:
        raise ValueError(f"unsupported setup operator: {operator!r}")
    return value if ok else None


def _scorecard_block(
    scorecard: Mapping[str, Any], family_id: Optional[str] = None
) -> Mapping[str, Any]:
    if family_id is not None:
        families = scorecard.get("families")
        if isinstance(families, Mapping):
            block = families.get(str(family_id))
            if isinstance(block, Mapping):
                return block
    return scorecard


def score_v4_features(
    scorecard: Mapping[str, Any],
    features: Mapping[str, Any],
    family_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Deterministic scorecard points and calibrated probability."""

    block = _scorecard_block(scorecard, family_id)
    axes = block.get("axes") or []
    components: List[Dict[str, Any]] = []
    total = 0
    for axis in axes:
        if not isinstance(axis, Mapping):
            continue
        feature = str(axis.get("feature") or "")
        value = _finite(features.get(feature))
        direction = str(axis.get("direction") or "high").lower()
        points = 0
        if value is not None:
            for cut in axis.get("cuts") or []:
                if not isinstance(cut, Mapping):
                    continue
                if direction == "low":
                    maximum = _finite(cut.get("maximum"))
                    if maximum is not None and value <= maximum:
                        points = max(points, int(cut.get("points", 0)))
                else:
                    minimum = _finite(cut.get("minimum"))
                    if minimum is not None and value >= minimum:
                        points = max(points, int(cut.get("points", 0)))
        points = max(0, min(int(axis.get("max_points", points)), points))
        total += points
        components.append(
            {
                "axis": axis.get("axis"),
                "feature": feature,
                "direction": direction,
                "value": value,
                "points": points,
                "max_points": int(axis.get("max_points", 0)),
            }
        )
    calibration = block.get("calibration") or {}
    probabilities = calibration.get("probability_by_total") or {}
    probability = _finite(probabilities.get(str(total)))
    if probability is None:
        probability = _finite(calibration.get("default_probability"))
    return {
        "axes": components,
        "score": int(total),
        "max_score": int(sum(int(axis.get("max_points", 0)) for axis in axes)),
        "probability": _round(probability, 8),
    }


def classify_ev_band(
    ev: float, bands: Sequence[Mapping[str, Any]]
) -> Dict[str, Any]:
    ordered = sorted(
        (dict(item) for item in bands if isinstance(item, Mapping)),
        key=lambda item: float(item.get("min_expected_value", -1e9)),
    )
    if not ordered:
        return {
            "id": "ev_negative",
            "min_expected_value": -1.0,
            "admission": "deny",
            "cap": 1.0,
        }
    selected = ordered[0]
    for band in ordered:
        if float(ev) >= float(band.get("min_expected_value", 0.0)):
            selected = band
    return selected


def evaluate_v4_candidate(
    bundle: Mapping[str, Any],
    family_id: str,
    features: Mapping[str, Any],
    payout_rate: Optional[float],
    *,
    state: Optional[Mapping[str, Any]] = None,
    require_production_evidence: bool = False,
) -> Dict[str, Any]:
    """Evaluate one candidate against the frozen playbook/scorecard fail-closed."""

    playbook = bundle.get("playbook") or {}
    scorecard = bundle.get("scorecard") or {}
    bands_doc = bundle.get("bands") or {}
    manifest = bundle.get("manifest") or {}
    bands = bands_doc.get("bands") if isinstance(bands_doc, Mapping) else bands_doc
    if not isinstance(bands, Sequence):
        bands = DEFAULT_EV_BANDS

    family = None
    for item in playbook.get("families") or []:
        if isinstance(item, Mapping) and str(item.get("family_id")) == str(family_id):
            family = item
            break

    state = state or {}
    reasons: List[str] = []
    if family is None:
        reasons.append("family_missing")
        family = {}

    status = str(family.get("status") or "excluded")
    if not _is_watch(family):
        reasons.append("family_excluded")

    setup = family.get("setup") or {}
    setup_value = _setup_matches(setup, features)
    if setup_value is None:
        reasons.append("setup_not_met")

    signal_ts = _finite(state.get("signal_timestamp"))
    if signal_ts is None:
        reasons.append("missing_timestamp")
    else:
        last_extreme = _finite(state.get("last_extreme_timestamp"))
        quiet_seconds = _finite(setup.get("quiet_seconds")) or 0.0
        if last_extreme is not None and signal_ts - last_extreme < quiet_seconds:
            reasons.append("not_fresh_extreme")
        last_entry = _finite(state.get("last_entry_timestamp"))
        cooldown_seconds = _finite(setup.get("cooldown_seconds")) or 0.0
        if last_entry is not None and signal_ts - last_entry < cooldown_seconds:
            reasons.append("cooldown_active")

    if state.get("entry_allowed") is not True:
        reasons.append("schedule_closed_or_preclose")

    scoring = score_v4_features(scorecard, features, family_id=family_id)
    probability = _finite(scoring.get("probability"))
    payout = _finite(payout_rate)
    if probability is None:
        reasons.append("calibration_missing")
    if payout is None or payout <= 0.0:
        reasons.append("payout_missing")
    if probability is not None and payout is not None and payout > 0.0:
        ev = expected_value(probability, payout)
    else:
        ev = None
    band = classify_ev_band(ev, bands) if ev is not None else {
        "id": "ev_unknown",
        "admission": "deny",
        "cap": 1.0,
        "min_expected_value": None,
    }
    if ev is None or str(band.get("admission")) != "allow":
        reasons.append(f"ev_band_deny:{band.get('id')}")

    evidence_status = str(manifest.get("evidence_status") or "")
    production_ready = bool(manifest.get("production_ready"))
    if require_production_evidence:
        if (
            not production_ready
            or evidence_status != "holdout_positive"
            or status != "production"
        ):
            reasons.append("bundle_not_production_ready")

    admission = "allow" if not reasons else "deny"
    return {
        "bundle_id": manifest.get("bundle_id") or playbook.get("bundle_id"),
        "family_id": family_id,
        "asset": family.get("asset"),
        "side": family.get("side"),
        "admission": admission,
        "reasons": reasons,
        "setup_feature": setup.get("feature"),
        "setup_value": _round(setup_value, 12),
        "score": scoring.get("score"),
        "max_score": scoring.get("max_score"),
        "axes": scoring.get("axes") or [],
        "probability": _round(probability, 8),
        "expected_value": _round(ev, 8),
        "band_id": band.get("id"),
        "band_cap": band.get("cap"),
        "payout_rate": _round(payout, 8),
        "evidence_status": evidence_status,
        "production_ready": production_ready,
        "require_production_evidence": bool(require_production_evidence),
    }


# ---------------------------------------------------------------------------
# Exact 60-second Blitz simulation
# ---------------------------------------------------------------------------


def resolve_tick_trade(
    tick_times: np.ndarray,
    tick_prices: np.ndarray,
    signal_timestamp: float,
    side: int,
    payout_rate: float,
    *,
    policy: BlitzPolicy = BlitzPolicy(),
) -> Optional[Dict[str, Any]]:
    """Resolve one Blitz trade at exact tick times with draw-neutral semantics."""

    if side not in (1, -1):
        raise ValueError("side must be +1 (CALL) or -1 (PUT)")
    if len(tick_times) == 0:
        return None
    entry_target = float(signal_timestamp) + float(policy.latency_seconds)
    entry_index = int(np.searchsorted(tick_times, entry_target, side="left"))
    if entry_index >= len(tick_times):
        return None
    entry_time = float(tick_times[entry_index])
    if entry_time - entry_target > float(policy.max_tick_gap_seconds):
        return None
    exit_target = (
        float(signal_timestamp)
        + float(policy.expiry_seconds)
        + float(policy.latency_seconds)
    )
    exit_index = int(np.searchsorted(tick_times, exit_target, side="left"))
    if exit_index >= len(tick_times):
        return None
    exit_time = float(tick_times[exit_index])
    if exit_time - exit_target > float(policy.max_tick_gap_seconds):
        return None
    entry_price = float(tick_prices[entry_index])
    exit_price = float(tick_prices[exit_index])
    delta = exit_price - entry_price
    if abs(delta) <= 1e-12:
        outcome = "draw"
        net_return = 0.0
    else:
        win = side * delta > 0
        outcome = "win" if win else "loss"
        net_return = float(payout_rate) if win else -1.0
    return {
        "entry_timestamp": entry_time,
        "expiry_timestamp": exit_time,
        "entry_price": entry_price,
        "exit_price": exit_price,
        "delta_price": delta,
        "outcome": outcome,
        "net_return": net_return,
    }


def simulate_family_trades(
    series: PriceSeries,
    tick_times: np.ndarray,
    tick_prices: np.ndarray,
    family: Mapping[str, Any],
    *,
    bundle: Optional[Mapping[str, Any]] = None,
    schedule: Optional[Any] = None,
    payout_rate: float = 0.85,
    policy: BlitzPolicy = BlitzPolicy(),
    require_production_evidence: bool = False,
    include_features: bool = True,
    apply_admission: bool = True,
) -> Dict[str, Any]:
    """Run one asset family over one price provenance.

    The signal clock is the bar close (``bar_ts + bar_seconds``). Entry is the
    first tick at/after ``signal + latency`` and expiry the first tick at/after
    ``signal + expiry + latency`` when within the max gap.
    """

    setup = family.get("setup") or {}
    feature_name = str(setup.get("feature") or "")
    values = series.features.get(feature_name)
    if values is None:
        return {"trades": [], "counters": {"missing_feature": 1}}
    side_name = str(family.get("side") or "PUT").upper()
    side = 1 if side_name == "CALL" else -1 if side_name == "PUT" else 0
    if side == 0:
        raise ValueError(f"invalid family side: {family.get('side')!r}")
    quiet_seconds = _finite(setup.get("quiet_seconds")) or 0.0
    cooldown_seconds = _finite(setup.get("cooldown_seconds")) or 0.0
    bar_seconds = float(policy.bar_seconds)
    family_id = str(family.get("family_id") or "")
    counters: Dict[str, int] = {
        "bars": len(series),
        "extreme_bars": 0,
        "quiet_blocked": 0,
        "cooldown_blocked": 0,
        "schedule_blocked": 0,
        "score_or_evidence_denied": 0,
        "missing_ticks": 0,
        "executed": 0,
    }
    trades: List[Dict[str, Any]] = []
    last_extreme_ts: Optional[float] = None
    last_entry_ts: Optional[float] = None
    for index in range(len(series)):
        value = float(values[index])
        if not math.isfinite(value):
            continue
        if _setup_matches(setup, {feature_name: value}) is None:
            continue
        signal_ts = float(series.ts[index]) + bar_seconds
        previous_extreme = last_extreme_ts
        last_extreme_ts = signal_ts
        counters["extreme_bars"] += 1
        if previous_extreme is not None and signal_ts - previous_extreme < quiet_seconds:
            counters["quiet_blocked"] += 1
            continue
        if last_entry_ts is not None and signal_ts - last_entry_ts < cooldown_seconds:
            counters["cooldown_blocked"] += 1
            continue
        if schedule is not None and not schedule.entry_allowed(signal_ts):
            counters["schedule_blocked"] += 1
            continue
        features_at_bar: Optional[Dict[str, Optional[float]]] = None
        evaluation: Optional[Dict[str, Any]] = None
        if include_features or bundle is not None:
            features_at_bar = feature_row(series, index)
        if bundle is not None:
            evaluation = evaluate_v4_candidate(
                bundle,
                family_id,
                features_at_bar or {},
                payout_rate,
                state={
                    "signal_timestamp": signal_ts,
                    "last_extreme_timestamp": previous_extreme,
                    "last_entry_timestamp": last_entry_ts,
                    "entry_allowed": True,
                },
                require_production_evidence=require_production_evidence,
            )
            if apply_admission and evaluation.get("admission") != "allow":
                counters["score_or_evidence_denied"] += 1
                continue
        resolved = resolve_tick_trade(
            tick_times,
            tick_prices,
            signal_ts,
            side,
            payout_rate,
            policy=policy,
        )
        if resolved is None:
            counters["missing_ticks"] += 1
            continue
        previous_entry = last_entry_ts
        last_entry_ts = signal_ts
        counters["executed"] += 1
        day = datetime.fromtimestamp(signal_ts, tz=timezone.utc).strftime("%Y-%m-%d")
        trade = {
            "asset": series.asset,
            "family_id": family_id,
            "provenance": series.provenance,
            "session_day": day,
            "bar_timestamp": float(series.ts[index]),
            "signal_timestamp": signal_ts,
            "side": side_name,
            "entry_timestamp": resolved["entry_timestamp"],
            "expiry_timestamp": resolved["expiry_timestamp"],
            "entry_price": resolved["entry_price"],
            "exit_price": resolved["exit_price"],
            "delta_price": resolved["delta_price"],
            "outcome": resolved["outcome"],
            "net_return": resolved["net_return"],
            "payout_rate": float(payout_rate),
            "feature_value": round(value, 12),
            "previous_extreme_timestamp": previous_extreme,
            "previous_entry_timestamp": previous_entry,
        }
        if features_at_bar is not None:
            trade["features"] = features_at_bar
        if evaluation is not None:
            trade["evaluation"] = evaluation
        trades.append(trade)
    return {"trades": trades, "counters": counters}


def _slice_trades(
    trades: Sequence[Mapping[str, Any]],
    provenance: str,
    *,
    days: Optional[Sequence[str]] = None,
    start_day: Optional[str] = None,
    end_day: Optional[str] = None,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    day_set = set(days) if days is not None else None
    for row in trades:
        if provenance and row.get("provenance") != provenance:
            continue
        day = str(row.get("session_day") or "")
        if day_set is not None and day not in day_set:
            continue
        if start_day is not None and day < start_day:
            continue
        if end_day is not None and day > end_day:
            continue
        out.append(dict(row))
    return out


def _observed_open_hours(
    series: PriceSeries,
    *,
    days: Optional[Sequence[str]] = None,
    end_day: Optional[str] = None,
    schedule: Optional[Any],
    bar_seconds: float = DEFAULT_BAR_SECONDS,
) -> float:
    day_set = set(days) if days is not None else None
    allowed = 0
    for index in range(len(series)):
        day = str(series.session_day[index])
        if day_set is not None and day not in day_set:
            continue
        if end_day is not None and day > end_day:
            continue
        signal_ts = float(series.ts[index]) + float(bar_seconds)
        if schedule is None or schedule.entry_allowed(signal_ts):
            allowed += 1
    return float(allowed) * float(bar_seconds) / 3600.0


def _binomial_upper_p(wins: int, n: int, p0: float) -> float:
    if n <= 0:
        return 1.0
    p0 = max(0.0, min(1.0, float(p0)))
    if wins <= 0:
        return 1.0
    if wins >= n:
        return min(1.0, p0 ** n)
    total = 0.0
    for k in range(int(wins), int(n) + 1):
        total += math.comb(int(n), k) * (p0 ** k) * ((1.0 - p0) ** (int(n) - k))
    return min(1.0, total)


def _bootstrap_metrics(
    trades: Sequence[Mapping[str, Any]],
    *,
    n_boot: int = DEFAULT_BOOTSTRAP_REPS,
    block_seconds: float = DEFAULT_BOOTSTRAP_BLOCK_SECONDS,
    seed: int = 42,
) -> Dict[str, Any]:
    if not trades:
        return {
            "reps": 0,
            "blocks": 0,
            "ev_ci90": [None, None],
            "ev_ci95": [None, None],
            "win_rate_ci95": [None, None],
        }
    groups: Dict[Tuple[str, int], List[Tuple[float, int]]] = {}
    for row in trades:
        signal_ts = _finite(row.get("signal_timestamp")) or 0.0
        block = int(signal_ts // float(block_seconds))
        key = (str(row.get("provenance") or ""), block)
        net = _finite(row.get("net_return"))
        if net is None:
            continue
        win = 1 if row.get("outcome") == "win" else 0
        groups.setdefault(key, []).append((float(net), win))
    block_values = [groups[key] for key in sorted(groups)]
    if not block_values:
        return {
            "reps": 0,
            "blocks": 0,
            "ev_ci90": [None, None],
            "ev_ci95": [None, None],
            "win_rate_ci95": [None, None],
        }
    rng = random.Random(int(seed))
    ev_samples: List[float] = []
    wr_samples: List[float] = []
    reps = max(100, int(n_boot))
    for _ in range(reps):
        total = 0.0
        count = 0
        wins = 0
        for _ in range(len(block_values)):
            chosen = block_values[rng.randrange(len(block_values))]
            for net, win in chosen:
                total += net
                count += 1
                wins += win
        if count:
            ev_samples.append(total / count)
            wr_samples.append(wins / count)
    ev_samples.sort()
    wr_samples.sort()

    def pct(values: Sequence[float], q: float) -> Optional[float]:
        if not values:
            return None
        position = min(len(values) - 1, max(0, int(round(q * (len(values) - 1)))))
        return round(float(values[position]), 6)

    return {
        "reps": reps,
        "blocks": len(block_values),
        "ev_ci90": [pct(ev_samples, 0.05), pct(ev_samples, 0.95)],
        "ev_ci95": [pct(ev_samples, 0.025), pct(ev_samples, 0.975)],
        "win_rate_ci95": [pct(wr_samples, 0.025), pct(wr_samples, 0.975)],
    }


def _metrics(
    trades: Sequence[Mapping[str, Any]],
    *,
    open_hours: float = 0.0,
    payout_rate: float = 0.85,
    bootstrap_reps: int = DEFAULT_BOOTSTRAP_REPS,
    bootstrap_block_seconds: float = DEFAULT_BOOTSTRAP_BLOCK_SECONDS,
) -> Dict[str, Any]:
    wins = sum(1 for row in trades if row.get("outcome") == "win")
    losses = sum(1 for row in trades if row.get("outcome") == "loss")
    draws = sum(1 for row in trades if row.get("outcome") == "draw")
    decisive = wins + losses
    net_returns = [
        float(row["net_return"])
        for row in trades
        if _finite(row.get("net_return")) is not None
    ]
    ev = sum(net_returns) / len(net_returns) if net_returns else None
    breakeven = 1.0 / (1.0 + float(payout_rate)) if payout_rate > 0 else None
    binom_p = (
        _binomial_upper_p(wins, decisive, breakeven)
        if breakeven is not None and decisive > 0
        else 1.0
    )
    per_day: Dict[str, Dict[str, Any]] = {}
    by_day: Dict[str, List[Mapping[str, Any]]] = {}
    for row in trades:
        by_day.setdefault(str(row.get("session_day") or ""), []).append(row)
    for day in sorted(by_day):
        rows = by_day[day]
        day_wins = sum(1 for row in rows if row.get("outcome") == "win")
        day_losses = sum(1 for row in rows if row.get("outcome") == "loss")
        day_draws = sum(1 for row in rows if row.get("outcome") == "draw")
        day_decisive = day_wins + day_losses
        day_returns = [
            float(row["net_return"])
            for row in rows
            if _finite(row.get("net_return")) is not None
        ]
        per_day[day] = {
            "trades": len(rows),
            "wins": day_wins,
            "losses": day_losses,
            "draws": day_draws,
            "win_rate": round(day_wins / day_decisive, 6) if day_decisive else None,
            "expected_value": round(sum(day_returns) / len(day_returns), 6) if day_returns else None,
        }
    return {
        "trades": len(trades),
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "decisive": decisive,
        "win_rate": round(wins / decisive, 6) if decisive else None,
        "expected_value": round(ev, 6) if ev is not None else None,
        "breakeven_win_rate": round(breakeven, 6) if breakeven is not None else None,
        "binomial_p_value": round(binom_p, 8),
        "observed_open_hours": round(float(open_hours), 4),
        "trades_per_hour": round(len(trades) / open_hours, 4) if open_hours > 0 else None,
        "per_day": per_day,
        "bootstrap": _bootstrap_metrics(
            trades,
            n_boot=bootstrap_reps,
            block_seconds=bootstrap_block_seconds,
        ),
    }


def simulate_bundle(
    bundle: Mapping[str, Any],
    data_by_asset: Mapping[str, AssetReplayData],
    schedules: Mapping[str, Optional[Any]],
    payout_rates: Mapping[str, float],
    *,
    policy: BlitzPolicy = BlitzPolicy(),
    discovery_end_day: str = DEFAULT_DISCOVERY_END_DAY,
    synth_validation_days: Sequence[str] = DEFAULT_SYNTH_VALIDATION_DAYS,
    live_days: Optional[Sequence[str]] = None,
    require_production_evidence: bool = False,
    bootstrap_reps: int = DEFAULT_BOOTSTRAP_REPS,
    bootstrap_block_seconds: float = DEFAULT_BOOTSTRAP_BLOCK_SECONDS,
) -> Dict[str, Any]:
    """Exact replay simulation of all families in a bundle by split."""

    playbook = bundle.get("playbook") or {}
    trades_by_family: Dict[str, Dict[str, Any]] = {}
    all_setup: List[Dict[str, Any]] = []
    all_admitted: List[Dict[str, Any]] = []
    for family in playbook.get("families") or []:
        if not isinstance(family, Mapping):
            continue
        asset = str(family.get("asset") or "")
        family_id = str(family.get("family_id") or "")
        if asset not in data_by_asset:
            continue
        data = data_by_asset[asset]
        schedule = schedules.get(asset)
        payout = float(payout_rates.get(asset, 0.85))
        setup_trades: List[Dict[str, Any]] = []
        admitted_trades: List[Dict[str, Any]] = []
        counters: Dict[str, Dict[str, Any]] = {}
        for provenance, series, ticks in (
            (SYNTHETIC_PROVENANCE, data.synthetic, data.synthetic_ticks),
            (LIVE_PROVENANCE, data.live, data.live_ticks),
        ):
            base = simulate_family_trades(
                series,
                ticks[0],
                ticks[1],
                family,
                bundle=None,
                schedule=schedule,
                payout_rate=payout,
                policy=policy,
                include_features=True,
            )
            admitted = simulate_family_trades(
                series,
                ticks[0],
                ticks[1],
                family,
                bundle=bundle,
                schedule=schedule,
                payout_rate=payout,
                policy=policy,
                require_production_evidence=require_production_evidence,
                include_features=True,
                apply_admission=True,
            )
            setup_trades.extend(base["trades"])
            admitted_trades.extend(admitted["trades"])
            counters[provenance] = {
                "setup": base["counters"],
                "admitted": admitted["counters"],
                "open_hours": round(
                    _observed_open_hours(
                        series,
                        schedule=schedule,
                        bar_seconds=policy.bar_seconds,
                    ),
                    4,
                ),
            }

        syn_series = data.synthetic
        live_series = data.live
        discovery_setup = _slice_trades(
            setup_trades, SYNTHETIC_PROVENANCE, end_day=discovery_end_day
        )
        synth_val_setup = _slice_trades(
            setup_trades, SYNTHETIC_PROVENANCE, days=synth_validation_days
        )
        live_val_setup = _slice_trades(
            setup_trades,
            LIVE_PROVENANCE,
            days=live_days if live_days is not None else None,
        )
        discovery_admitted = _slice_trades(
            admitted_trades, SYNTHETIC_PROVENANCE, end_day=discovery_end_day
        )
        synth_val_admitted = _slice_trades(
            admitted_trades, SYNTHETIC_PROVENANCE, days=synth_validation_days
        )
        live_val_admitted = _slice_trades(
            admitted_trades,
            LIVE_PROVENANCE,
            days=live_days if live_days is not None else None,
        )
        discovery_hours = _observed_open_hours(
            syn_series,
            end_day=discovery_end_day,
            schedule=schedule,
            bar_seconds=policy.bar_seconds,
        )
        synth_val_hours = _observed_open_hours(
            syn_series,
            days=synth_validation_days,
            schedule=schedule,
            bar_seconds=policy.bar_seconds,
        )
        live_val_hours = _observed_open_hours(
            live_series,
            days=live_days if live_days is not None else None,
            schedule=schedule,
            bar_seconds=policy.bar_seconds,
        )
        combined_val_setup = synth_val_setup + live_val_setup
        combined_val_admitted = synth_val_admitted + live_val_admitted
        combined_hours = synth_val_hours + live_val_hours
        trades_by_family[family_id] = {
            "asset": asset,
            "family_id": family_id,
            "payout_rate": payout,
            "split_definitions": {
                "discovery_synthetic_days": f"<= {discovery_end_day}",
                "synth_validation_days": list(synth_validation_days),
                "live_days": list(live_days) if live_days is not None else "all_live",
            },
            "counters": counters,
            "setup": {
                "discovery": _metrics(
                    discovery_setup,
                    open_hours=discovery_hours,
                    payout_rate=payout,
                    bootstrap_reps=bootstrap_reps,
                    bootstrap_block_seconds=bootstrap_block_seconds,
                ),
                "validation_synth": _metrics(
                    synth_val_setup,
                    open_hours=synth_val_hours,
                    payout_rate=payout,
                    bootstrap_reps=bootstrap_reps,
                    bootstrap_block_seconds=bootstrap_block_seconds,
                ),
                "validation_live": _metrics(
                    live_val_setup,
                    open_hours=live_val_hours,
                    payout_rate=payout,
                    bootstrap_reps=bootstrap_reps,
                    bootstrap_block_seconds=bootstrap_block_seconds,
                ),
                "validation_combined": _metrics(
                    combined_val_setup,
                    open_hours=combined_hours,
                    payout_rate=payout,
                    bootstrap_reps=bootstrap_reps,
                    bootstrap_block_seconds=bootstrap_block_seconds,
                ),
            },
            "admitted": {
                "discovery": _metrics(
                    discovery_admitted,
                    open_hours=discovery_hours,
                    payout_rate=payout,
                    bootstrap_reps=bootstrap_reps,
                    bootstrap_block_seconds=bootstrap_block_seconds,
                ),
                "validation_synth": _metrics(
                    synth_val_admitted,
                    open_hours=synth_val_hours,
                    payout_rate=payout,
                    bootstrap_reps=bootstrap_reps,
                    bootstrap_block_seconds=bootstrap_block_seconds,
                ),
                "validation_live": _metrics(
                    live_val_admitted,
                    open_hours=live_val_hours,
                    payout_rate=payout,
                    bootstrap_reps=bootstrap_reps,
                    bootstrap_block_seconds=bootstrap_block_seconds,
                ),
                "validation_combined": _metrics(
                    combined_val_admitted,
                    open_hours=combined_hours,
                    payout_rate=payout,
                    bootstrap_reps=bootstrap_reps,
                    bootstrap_block_seconds=bootstrap_block_seconds,
                ),
            },
            "_setup_trades": setup_trades,
            "_admitted_trades": admitted_trades,
            "_split_admitted": {
                "discovery": discovery_admitted,
                "validation_synth": synth_val_admitted,
                "validation_live": live_val_admitted,
                "validation_combined": combined_val_admitted,
            },
            "_split_setup": {
                "discovery": discovery_setup,
                "validation_synth": synth_val_setup,
                "validation_live": live_val_setup,
                "validation_combined": combined_val_setup,
            },
        }
        all_setup.extend(setup_trades)
        all_admitted.extend(admitted_trades)

    return {
        "schema_version": "1.0.0",
        "policy": policy.to_dict(),
        "require_production_evidence": bool(require_production_evidence),
        "families": trades_by_family,
        "all_setup_trades": all_setup,
        "all_admitted_trades": all_admitted,
        "data_tail": {
            symbol: {
                "synthetic_last_bar": float(data.synthetic.ts[-1]) if len(data.synthetic) else None,
                "live_last_bar": float(data.live.ts[-1]) if len(data.live) else None,
                "live_last_tick": (
                    float(data.live_ticks[0][-1])
                    if len(data.live_ticks[0])
                    else None
                ),
                "synthetic_ticks": int(len(data.synthetic_ticks[0])),
                "live_ticks": int(len(data.live_ticks[0])),
            }
            for symbol, data in data_by_asset.items()
        },
    }


# ---------------------------------------------------------------------------
# Bundle load/verify/explain
# ---------------------------------------------------------------------------


def load_bundle(bundle_dir: Path | str) -> Dict[str, Any]:
    root = Path(bundle_dir)
    return {
        "playbook": _read_json(root / "playbook.json"),
        "scorecard": _read_json(root / "scorecard.json"),
        "bands": _read_json(root / "bands.json"),
        "manifest": _read_json(root / "manifest.json"),
        "examples": {
            "worked_example": _read_json(root / "examples" / "worked_example.json"),
        },
        "bundle_dir": str(root),
    }


def verify_bundle(bundle_dir: Path | str) -> Dict[str, Any]:
    root = Path(bundle_dir)
    issues: List[str] = []
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        return {"ok": False, "issues": ["missing manifest.json"], "manifest": {}}
    manifest = _read_json(manifest_path)
    if manifest.get("schema_version") != PLAYBOOK_V4_SCHEMA_VERSION:
        issues.append(
            f"manifest schema_version={manifest.get('schema_version')!r}; expected {PLAYBOOK_V4_SCHEMA_VERSION!r}"
        )
    if manifest.get("bundle_id") != BUNDLE_ID:
        issues.append(f"manifest bundle_id={manifest.get('bundle_id')!r}")
    files = manifest.get("files") or {}
    required = (
        "playbook.json",
        "scorecard.json",
        "bands.json",
        "examples/worked_example.json",
    )
    for rel in required:
        path = root / rel
        if not path.is_file():
            issues.append(f"missing file: {rel}")
            continue
        expected = files.get(rel)
        if not expected:
            issues.append(f"manifest has no hash for {rel}")
            continue
        actual = _sha256(path)
        if actual != expected:
            issues.append(f"hash mismatch for {rel}")
    for rel, expected in files.items():
        path = root / rel
        if not path.is_file():
            issues.append(f"manifest lists missing file: {rel}")
            continue
        if _sha256(path) != expected:
            issues.append(f"hash mismatch for {rel}")
    playbook = _read_json(root / "playbook.json")
    scorecard = _read_json(root / "scorecard.json")
    bands = _read_json(root / "bands.json")
    if playbook.get("schema_version") != PLAYBOOK_V4_SCHEMA_VERSION:
        issues.append("playbook schema_version mismatch")
    if scorecard.get("schema_version") != SCORECARD_V4_SCHEMA_VERSION:
        issues.append("scorecard schema_version mismatch")
    if bands.get("schema_version") != BANDS_V4_SCHEMA_VERSION:
        issues.append("bands schema_version mismatch")
    if playbook.get("feature_schema_version") != PRICE_FEATURE_SCHEMA_VERSION:
        issues.append("playbook feature_schema_version mismatch")
    if not playbook.get("families"):
        issues.append("playbook has no families")
    seen_family_ids: set[str] = set()
    layer_assets = set(
        str(key)
        for key in (manifest.get("asset_layers") or {}).keys()
        if str(key)
    )
    declared_assets = [
        str(item)
        for item in (manifest.get("assets") or [])
        if str(item)
    ]
    family_assets: set[str] = set()
    family_blocks = scorecard.get("families")
    has_family_blocks = isinstance(family_blocks, Mapping) and bool(family_blocks)
    for family in playbook.get("families") or []:
        if not isinstance(family, Mapping):
            continue
        family_id = str(family.get("family_id") or "")
        if not family_id:
            issues.append("playbook family has empty family_id")
            continue
        if family_id in seen_family_ids:
            issues.append(f"duplicate family_id {family_id!r}")
        seen_family_ids.add(family_id)
        family_asset = str(family.get("asset") or "")
        if family_asset:
            family_assets.add(family_asset)
        if has_family_blocks:
            block = family_blocks.get(family_id)
            if not isinstance(block, Mapping):
                issues.append(f"scorecard missing family block for {family_id!r}")
                continue
            if not block.get("axes"):
                issues.append(f"scorecard family {family_id!r} has no axes")
            if not (block.get("calibration") or {}).get("probability_by_total"):
                issues.append(f"scorecard family {family_id!r} has no probability table")
    if not has_family_blocks:
        if not scorecard.get("axes"):
            issues.append("scorecard has no axes")
        if not (scorecard.get("calibration") or {}).get("probability_by_total"):
            issues.append("scorecard has no probability calibration table")
    if layer_assets:
        for symbol in sorted(family_assets - layer_assets):
            issues.append(f"family asset {symbol!r} missing from manifest asset_layers")
        for symbol in sorted(layer_assets - family_assets):
            issues.append(f"manifest asset_layers {symbol!r} has no families")
    for symbol in declared_assets:
        if layer_assets and symbol not in layer_assets:
            issues.append(f"manifest asset {symbol!r} missing from asset_layers")
    if declared_assets:
        for symbol in sorted(family_assets - set(declared_assets)):
            issues.append(f"family asset {symbol!r} missing from manifest assets")
    if not bands.get("bands"):
        issues.append("bands has no bands")
    if manifest.get("production_ready") and manifest.get("evidence_status") != "holdout_positive":
        issues.append("production_ready requires evidence_status=holdout_positive")
    return {"ok": not issues, "issues": issues, "manifest": manifest}


def explain_bundle_candidate(
    bundle: Mapping[str, Any],
    payload: Mapping[str, Any],
    *,
    require_production_evidence: bool = False,
) -> Dict[str, Any]:
    family_id = str(payload.get("family_id") or "")
    if not family_id:
        families = (bundle.get("playbook") or {}).get("families") or []
        if families:
            family_id = str(families[0].get("family_id") or "")
    features = payload.get("features") or {}
    state = payload.get("state") or {}
    if not state:
        state = {
            "signal_timestamp": payload.get("signal_timestamp"),
            "last_extreme_timestamp": payload.get("last_extreme_timestamp"),
            "last_entry_timestamp": payload.get("last_entry_timestamp"),
            "entry_allowed": payload.get("entry_allowed"),
        }
    payout = payload.get("payout_rate")
    evaluation = evaluate_v4_candidate(
        bundle,
        family_id,
        features,
        payout,
        state=state,
        require_production_evidence=require_production_evidence,
    )
    return {
        "bundle_id": (bundle.get("manifest") or {}).get("bundle_id"),
        "schema_version": (bundle.get("manifest") or {}).get("schema_version"),
        "evidence_status": (bundle.get("manifest") or {}).get("evidence_status"),
        "production_ready": (bundle.get("manifest") or {}).get("production_ready"),
        "asset": payload.get("asset"),
        "family_id": family_id,
        "recorded": payload.get("recorded"),
        "evaluation": evaluation,
    }


# ---------------------------------------------------------------------------
# Builder and report
# ---------------------------------------------------------------------------


def _scorecard_axes_from_discovery(
    discovery_trades: Sequence[Mapping[str, Any]],
    *,
    setup_feature: str = DEFAULT_FEATURE,
    pivot_feature: str = "rsi_72",
    prior_alpha: float = 2.0,
    prior_beta: float = 2.0,
) -> Dict[str, Any]:
    setup_values = [
        _finite((row.get("features") or {}).get(setup_feature))
        for row in discovery_trades
    ]
    setup_clean = [value for value in setup_values if value is not None]
    if setup_clean:
        median_setup = float(np.quantile(setup_clean, 0.50))
        high_setup = float(np.quantile(setup_clean, 0.80))
    else:
        median_setup = 0.0
        high_setup = 0.0
    axes: List[Dict[str, Any]] = [
        {
            "axis": "overextension",
            "feature": setup_feature,
            "direction": "high",
            "max_points": 2,
            "cuts": [
                {"minimum": _round(median_setup, 12), "points": 1},
                {"minimum": _round(high_setup, 12), "points": 2},
            ],
            "missing_value_policy": "zero_axis_points",
        }
    ]
    pivot_values = [
        _finite((row.get("features") or {}).get(pivot_feature))
        for row in discovery_trades
    ]
    pivot_clean = [value for value in pivot_values if value is not None]
    if len(pivot_clean) >= 2:
        pivot_median = float(np.quantile(pivot_clean, 0.50))
        axes.append(
            {
                "axis": "momentum_stretch",
                "feature": pivot_feature,
                "direction": "high",
                "max_points": 1,
                "cuts": [{"minimum": _round(pivot_median, 12), "points": 1}],
                "missing_value_policy": "zero_axis_points",
            }
        )
    return {
        "axes": axes,
        "prior_alpha": float(prior_alpha),
        "prior_beta": float(prior_beta),
    }


def _scorecard_without_probability(axes: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    return {"axes": list(axes), "calibration": {"probability_by_total": {}}}


def _preliminary_total_scores(
    axes: Sequence[Mapping[str, Any]], trades: Sequence[Mapping[str, Any]]
) -> List[int]:
    scorecard = _scorecard_without_probability(axes)
    totals: List[int] = []
    for row in trades:
        result = score_v4_features(scorecard, row.get("features") or {})
        totals.append(int(result.get("score") or 0))
    return totals


def _fit_probability_calibration(
    axes: Sequence[Mapping[str, Any]],
    discovery_trades: Sequence[Mapping[str, Any]],
    *,
    prior_alpha: float = 2.0,
    prior_beta: float = 2.0,
) -> Dict[str, Any]:
    max_score = int(sum(int(axis.get("max_points", 0)) for axis in axes))
    counts: Dict[int, Dict[str, int]] = {
        score: {"wins": 0, "losses": 0, "draws": 0} for score in range(max_score + 1)
    }
    totals = _preliminary_total_scores(axes, discovery_trades)
    global_wins = 0
    global_losses = 0
    for row, score in zip(discovery_trades, totals):
        bucket = counts.setdefault(score, {"wins": 0, "losses": 0, "draws": 0})
        outcome = str(row.get("outcome") or "")
        if outcome == "win":
            bucket["wins"] += 1
            global_wins += 1
        elif outcome == "loss":
            bucket["losses"] += 1
            global_losses += 1
        elif outcome == "draw":
            bucket["draws"] += 1
    global_probability = (global_wins + prior_alpha) / (
        global_wins + global_losses + prior_alpha + prior_beta
    )
    probabilities: Dict[str, float] = {}
    table_counts: Dict[str, Dict[str, int]] = {}
    for score in sorted(counts):
        bucket = counts[score]
        decisive = bucket["wins"] + bucket["losses"]
        if decisive > 0:
            probability = (bucket["wins"] + prior_alpha) / (
                decisive + prior_alpha + prior_beta
            )
        else:
            probability = global_probability
        probabilities[str(score)] = round(float(probability), 8)
        table_counts[str(score)] = dict(bucket)
    return {
        "method": "beta_binomial_score_table",
        "prior_alpha": float(prior_alpha),
        "prior_beta": float(prior_beta),
        "probability_by_total": probabilities,
        "discovery_counts_by_total": table_counts,
        "discovery_events": len(discovery_trades),
        "default_probability": round(float(global_probability), 8),
    }


def _derive_family_axes(
    spec: Mapping[str, Any],
    discovery_trades: Sequence[Mapping[str, Any]],
    fallback_values: Mapping[str, np.ndarray],
    *,
    setup_feature: str,
    default_direction: str,
) -> Dict[str, Any]:
    """Derive deterministic family-local scorecard axes from discovery only."""

    axis_specs = spec.get("axes")
    if not axis_specs:
        axis_specs = (
            {
                "axis": "overextension",
                "feature": setup_feature,
                "direction": default_direction,
                "max_points": 2,
            },
            {
                "axis": "momentum_stretch",
                "feature": "rsi_72",
                "direction": default_direction,
                "max_points": 1,
            },
        )
    axes: List[Dict[str, Any]] = []
    for axis_spec in axis_specs:
        if not isinstance(axis_spec, Mapping):
            continue
        feature = str(axis_spec.get("feature") or "")
        direction = str(axis_spec.get("direction") or "high").lower()
        if direction not in ("high", "low"):
            direction = "high"
        max_points = max(1, min(2, int(axis_spec.get("max_points", 1) or 1)))
        trade_values = [
            value
            for row in discovery_trades
            for value in [_finite((row.get("features") or {}).get(feature))]
            if value is not None
        ]
        source = trade_values
        if len(source) < 2:
            fallback = fallback_values.get(feature)
            if fallback is not None:
                arr = np.asarray(fallback, dtype=np.float64)
                source = [float(v) for v in arr[np.isfinite(arr)]]
        if not source:
            cuts: List[Dict[str, Any]] = []
        else:
            median = float(np.quantile(source, 0.50))
            if direction == "low":
                cuts = [{"maximum": _round(median, 12), "points": 1}]
                if max_points >= 2:
                    low80 = float(np.quantile(source, 0.20))
                    cuts.append({"maximum": _round(low80, 12), "points": 2})
            else:
                cuts = [{"minimum": _round(median, 12), "points": 1}]
                if max_points >= 2:
                    high80 = float(np.quantile(source, 0.80))
                    cuts.append({"minimum": _round(high80, 12), "points": 2})
        axes.append(
            {
                "axis": str(axis_spec.get("axis") or feature or "axis"),
                "feature": feature,
                "direction": direction,
                "max_points": max_points,
                "cuts": cuts,
                "missing_value_policy": "zero_axis_points",
            }
        )
    return {
        "axes": axes,
        "prior_alpha": 2.0,
        "prior_beta": 2.0,
    }


def _bundle_skeleton(
    *,
    asset: str,
    active_id: Optional[int],
    payout_rate: Optional[float],
    payout_source: str,
    payout_verified_live: bool,
    lane_tradable: bool,
    families: Sequence[Mapping[str, Any]],
    scorecard: Mapping[str, Any],
    bands: Sequence[Mapping[str, Any]],
    created_at: str,
    assets: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    asset_list = [str(item) for item in (assets or [asset])]
    multi_asset = len(asset_list) > 1
    playbook = {
        "schema_version": PLAYBOOK_V4_SCHEMA_VERSION,
        "bundle_id": BUNDLE_ID,
        "signal_generation": SIGNAL_GENERATION,
        "feature_schema_version": PRICE_FEATURE_SCHEMA_VERSION,
        "label_contract_version": PRICE_LABEL_CONTRACT_VERSION,
        "created_at": created_at,
        "evidence_status": "discovery_only",
        "production_ready": False,
        "scope": {
            "expiry_seconds": EXPIRY_SECONDS,
            "catalog": "17_asset_active_catalog",
            "assets_with_layers": asset_list,
            "asset_count": len(asset_list),
            "asset_specific_layers": True,
            "data": "price_only_5s_bars_and_ticks",
            "runtime_activation": "demo_watch_only_production_fail_closed",
        },
        "no_trade_policy": NO_TRADE_POLICY,
        "families": [dict(family) for family in families],
        "notes": [
            "Price-only v4 research bundle; asset-specific multi-family layer.",
            "Runtime adapter price_v4 supports explicit demo-only watch mode; production/live remains fail-closed until holdout gates pass.",
            "V5 raw broker channels (spread, volume, mood, candles-generated) are explicitly out of scope.",
        ],
    }
    scorecard_doc = {
        "schema_version": SCORECARD_V4_SCHEMA_VERSION,
        "scorecard_id": SCORECARD_ID,
        "feature_schema_version": PRICE_FEATURE_SCHEMA_VERSION,
        "signal_generation": SIGNAL_GENERATION,
        "axes": list(scorecard.get("axes") or []),
        "calibration": dict(scorecard.get("calibration") or {}),
        "families": {
            str(fid): {
                "axes": list(block.get("axes") or []),
                "calibration": dict(block.get("calibration") or {}),
            }
            for fid, block in (scorecard.get("families") or {}).items()
        },
        "evaluation": {},
    }
    bands_doc = {
        "schema_version": BANDS_V4_SCHEMA_VERSION,
        "bands": [dict(item) for item in bands],
        "EV_definition": "EV = p_win * payout - (1 - p_win), draws neutral",
    }
    manifest = {
        "bundle_id": BUNDLE_ID,
        "schema_version": PLAYBOOK_V4_SCHEMA_VERSION,
        "scorecard_id": SCORECARD_ID,
        "signal_generation": SIGNAL_GENERATION,
        "feature_schema_version": PRICE_FEATURE_SCHEMA_VERSION,
        "label_contract_version": PRICE_LABEL_CONTRACT_VERSION,
        "created_at": created_at,
        "tool_version": TOOL_VERSION,
        "asset": "MULTI_ASSET" if multi_asset else asset,
        "assets": asset_list,
        "asset_layers": {},
        "active_id": None if multi_asset else active_id,
        "payout_rate": None if multi_asset else payout_rate,
        "payout_source": "per_asset" if multi_asset else payout_source,
        "payout_verified_live": bool(payout_verified_live),
        "lane_tradable": bool(lane_tradable),
        "family_ids": [str(family.get("family_id")) for family in families],
        "family_count": len(families),
        "evidence_status": "discovery_only",
        "production_ready": False,
        "promotion": {
            "status": "rejected",
            "note": "Not production-ready until every validation gate passes; applies to forward watch validation.",
        },
        "files": {},
        "gates": {},
        "families": {},
        "validation": {},
    }
    return {
        "playbook": playbook,
        "scorecard": scorecard_doc,
        "bands": bands_doc,
        "manifest": manifest,
    }


def _gates_and_status(
    simulation: Mapping[str, Any],
    family_id: str,
    *,
    min_discovery_events: int,
    min_synth_validation_events: int,
    min_live_validation_events: int,
    min_live_validation_days: int,
    search_family_size: int,
    payout_verified_live: bool,
    lane_tradable: bool,
) -> Dict[str, Any]:
    fam = (simulation.get("families") or {}).get(family_id) or {}
    admitted = fam.get("admitted") or {}
    discovery = admitted.get("discovery") or {}
    synth_val = admitted.get("validation_synth") or {}
    live_val = admitted.get("validation_live") or {}
    combined = admitted.get("validation_combined") or {}
    discovery_events = int(discovery.get("trades") or 0)
    synth_events = int(synth_val.get("trades") or 0)
    live_events = int(live_val.get("trades") or 0)
    live_days = len((live_val.get("per_day") or {}).keys())
    evs = [
        _finite(discovery.get("expected_value")),
        _finite(synth_val.get("expected_value")),
        _finite(live_val.get("expected_value")),
        _finite(combined.get("expected_value")),
    ]
    positive_evs = bool(evs and all(value is not None and value > 0.0 for value in evs))
    lower_bounds = [
        _finite(((synth_val.get("bootstrap") or {}).get("ev_ci90") or [None, None])[0]),
        _finite(((live_val.get("bootstrap") or {}).get("ev_ci90") or [None, None])[0]),
    ]
    ci_lower_positive = bool(
        lower_bounds and all(value is not None and value > 0.0 for value in lower_bounds)
    )
    live_p = _finite(live_val.get("binomial_p_value"))
    combined_p = _finite(combined.get("binomial_p_value"))
    test_p = min(
        value for value in [live_p, combined_p] if value is not None
    ) if (live_p is not None or combined_p is not None) else 1.0
    adjusted_p = min(1.0, float(test_p) * float(max(1, search_family_size)))
    multiplicity_significant = adjusted_p < 0.05
    gates = {
        "discovery_present": discovery_events > 0,
        "discovery_events_gate": discovery_events >= int(min_discovery_events),
        "synth_validation_present": synth_events > 0,
        "synth_validation_events_gate": synth_events >= int(min_synth_validation_events),
        "live_validation_present": live_events > 0,
        "live_validation_events_gate": live_events >= int(min_live_validation_events),
        "live_validation_days_gate": live_days >= int(min_live_validation_days),
        "validation_ev_positive": positive_evs,
        "validation_ev_ci_lower_positive": ci_lower_positive,
        "multiplicity_adjusted_significant": multiplicity_significant,
        "payout_verified_live": bool(payout_verified_live),
        "lane_tradable": bool(lane_tradable),
    }
    production_ready = all(gates.values())
    if synth_events == 0 and live_events == 0:
        evidence_status = "discovery_only"
    elif production_ready:
        evidence_status = "holdout_positive"
    elif (
        not gates["live_validation_events_gate"]
        or not gates["live_validation_days_gate"]
    ):
        evidence_status = "insufficient_validation"
    else:
        evidence_status = "validation_failed"
    return {
        "gates": gates,
        "production_ready": production_ready,
        "evidence_status": evidence_status,
        "multiplicity": {
            "candidate_rules_scanned": int(search_family_size),
            "validation_live_p_value": live_p,
            "validation_combined_p_value": combined_p,
            "adjusted_p_value": round(adjusted_p, 8),
            "method": "Bonferroni upper bound over research rule scan",
        },
    }


def _report_markdown(report: Mapping[str, Any]) -> str:
    manifest = report.get("manifest") or {}
    summaries = report.get("family_summaries") or {}
    sim_families = (report.get("simulation") or {}).get("summary_by_family") or {}
    family_ids = list(summaries.keys()) or list(sim_families.keys())
    assets = [str(item) for item in (manifest.get("assets") or []) if str(item)]
    if not assets:
        assets = [str(manifest.get("asset") or "AXY")]
    multi_asset = len(assets) > 1
    asset_summaries = report.get("asset_summaries") or {}
    lines: List[str] = [
        "# V4 Price-Only Playbook + Scorecard Report",
        "",
        f"- Bundle: `{manifest.get('bundle_id')}` (`{manifest.get('schema_version')}`)",
        f"- Evidence status: `{manifest.get('evidence_status')}`",
        f"- Production ready: `{manifest.get('production_ready')}`",
        (
            f"- Asset layers: `{len(assets)}` assets (`{', '.join(assets)}`) "
            f"— `{len(family_ids)}` setup families"
            if multi_asset
            else f"- Asset layer: `{manifest.get('asset')}` — `{len(family_ids)}` setup families"
        ),
        (
            f"- Payout: per-asset metadata/logs (source `{manifest.get('payout_source')}`, "
            f"live-verified `{manifest.get('payout_verified_live')}`)"
            if multi_asset
            else (
                f"- Payout: `{manifest.get('payout_rate')}` (source "
                f"`{manifest.get('payout_source')}`, live-verified "
                f"`{manifest.get('payout_verified_live')}`)"
            )
        ),
        f"- Lane tradable in official catalog: `{manifest.get('lane_tradable')}`",
        "",
        "## Aggregate gates",
        "",
        "| Gate | Result |",
        "|---|---|",
    ]
    for name, value in sorted((manifest.get("gates") or {}).items()):
        lines.append(f"| `{name}` | `{value}` |")
    if asset_summaries:
        lines.extend(
            [
                "",
                "## Asset summary",
                "",
                "| Asset | Payout | Families | Watch | Excluded | Production ready |",
                "|---|---:|---:|---:|---:|---|",
            ]
        )
        for symbol in assets:
            item = asset_summaries.get(symbol) or {}
            families = item.get("families") or item.get("family_ids") or []
            watch = item.get("watch_families") or item.get("watch_family_ids") or []
            excluded = item.get("excluded_families") or [
                fid
                for fid in families
                if fid not in set(watch)
            ]
            lines.append(
                f"| `{symbol}` | {item.get('payout_rate')} | {len(families)} | "
                f"{len(watch)} | {len(excluded)} | "
                f"`{item.get('production_ready')}` |"
            )
    multiplicity = report.get("multiplicity") or {}
    lines.extend(
        [
            "",
            "## Multiple-testing audit",
            "",
            f"- Candidate rules scanned in research screen: `{multiplicity.get('candidate_rules_scanned')}`",
            f"- Method: `{multiplicity.get('method')}`",
            f"- Max adjusted p-value across families: `{multiplicity.get('max_adjusted_p_value')}`",
        ]
    )
    families_mult = multiplicity.get("families") or {}
    if families_mult:
        lines.extend(
            ["", "| Family | Live p | Combined p | Adjusted p |", "|---|---:|---:|---:|"]
        )
        for fid in family_ids:
            item = families_mult.get(fid) or {}
            lines.append(
                f"| `{fid}` | {item.get('validation_live_p_value')} | "
                f"{item.get('validation_combined_p_value')} | {item.get('adjusted_p_value')} |"
            )

    lines.extend(
        [
            "",
            "## Setup family summary (admitted trades)",
            "",
            "| Asset | Family | Status | Side | Setup | Discovery n / EV | Synth val n / EV | Live n / EV |",
            "|---|---|---|---|---|---:|---:|---:|",
        ]
    )
    for fid in family_ids:
        summary = summaries.get(fid) or {}
        setup = summary.get("setup") or {}
        sim = sim_families.get(fid) or {}
        admitted = sim.get("admitted") or {}

        def _fmt(split: str) -> str:
            metrics = admitted.get(split) or {}
            return f"{metrics.get('trades', 0)} / {metrics.get('expected_value')}"

        setup_text = (
            f"{str(setup.get('feature'))} {setup.get('operator')} "
            f"{setup.get('threshold')}"
        )
        lines.append(
            f"| `{summary.get('asset') or sim.get('asset')}` | `{fid}` | "
            f"{summary.get('status')} | {summary.get('side')} | "
            f"`{setup_text}` | {_fmt('discovery')} | {_fmt('validation_synth')} | "
            f"{_fmt('validation_live')} |"
        )
    for fid in family_ids:
        summary = summaries.get(fid) or {}
        sim = sim_families.get(fid) or {}
        axes = summary.get("scorecard_axes") or []
        calibration = summary.get("calibration") or {}
        lines.extend(
            [
                "",
                f"## Family `{fid}` ({summary.get('asset') or sim.get('asset')})",
                "",
            ]
        )
        if summary.get("description"):
            lines.append(str(summary["description"]))
        if summary.get("status"):
            lines.append(f"Status: `{summary.get('status')}`")
        if axes:
            lines.append("")
            lines.append("Scorecard axes:")
            for axis in axes:
                lines.append(
                    f"- `{axis.get('axis')}` feature `{axis.get('feature')}` "
                    f"direction `{axis.get('direction')}` max `{axis.get('max_points')}` "
                    f"cuts `{axis.get('cuts')}`"
                )
        probability = calibration.get("probability_by_total") or {}
        if probability:
            lines.append("")
            lines.append(f"Calibrated probability by total score: `{probability}`")
        for split_key, label in (
            ("discovery", "Discovery synthetic"),
            ("validation_synth", "Validation synthetic"),
            ("validation_live", "Validation live"),
            ("validation_combined", "Validation combined"),
        ):
            for metric_group in ("setup", "admitted"):
                metrics = (sim.get(metric_group) or {}).get(split_key) or {}
                lines.extend(
                    [
                        "",
                        f"### {label} ({metric_group})",
                        "",
                        f"- Trades: `{metrics.get('trades')}`; wins/losses/draws: `{metrics.get('wins')}`/`{metrics.get('losses')}`/`{metrics.get('draws')}`",
                        f"- Win rate: `{metrics.get('win_rate')}` (breakeven `{metrics.get('breakeven_win_rate')}`); EV: `{metrics.get('expected_value')}`",
                        f"- Trades/hour (observed open hours `{metrics.get('observed_open_hours')}`): `{metrics.get('trades_per_hour')}`",
                        f"- Bootstrap EV 90% CI: `{(metrics.get('bootstrap') or {}).get('ev_ci90')}`; 95% CI: `{(metrics.get('bootstrap') or {}).get('ev_ci95')}`",
                        f"- Binomial p-value: `{metrics.get('binomial_p_value')}`",
                    ]
                )
                per_day = metrics.get("per_day") or {}
                if per_day:
                    lines.append("")
                    lines.append("| Day | Trades | Win rate | EV |")
                    lines.append("|---|---:|---:|---:|")
                    for day, row in sorted(per_day.items()):
                        lines.append(
                            f"| {day} | {row.get('trades')} | {row.get('win_rate')} | {row.get('expected_value')} |"
                        )
    research = manifest.get("research") or {}
    selection_note = research.get("selection_note") if isinstance(research, Mapping) else None
    lines.extend(
        [
            "",
            "## Honest interpretation",
            "",
            (
                f"The bundle defines {len(assets)} asset layers with {len(family_ids)} "
                "price-only setup families. Retrospective discovery/synthetic/live point "
                "estimates are recorded per family, but live support is far below the "
                "minimum support gate, bootstrap EV lower bounds cross zero, "
                "multiplicity-adjusted evidence is non-significant, and several payouts "
                "are not verified from live payout logs. They are research watch "
                "candidates, not validated production edges; the explicit demo-only "
                "price_v4 adapter may trade enabled watch families to collect real demo "
                "outcomes/failures."
            ),
            "",
            (
                str(selection_note)
                if selection_note
                else "Template selection and validation remain research-only."
            ),
            "",
            "V5 should explore raw broker channels (spread, volume, traders-mood, secondary "
            "candles-generated stream) and continue forward live observation before any "
            "promotion.",
            "",
        ]
    )
    return "\n".join(lines)


def _aggregate_family_results(
    family_results: Mapping[str, Mapping[str, Any]],
) -> Tuple[Dict[str, bool], str, bool]:
    if not family_results:
        return {}, "discovery_only", False
    gate_keys = sorted(next(iter(family_results.values()))["gates"].keys())
    gates = {
        key: all(bool(item["gates"].get(key)) for item in family_results.values())
        for key in gate_keys
    }
    statuses = [str(item.get("status") or "") for item in family_results.values()]
    production_ready = bool(
        gates
        and all(gates.values())
        and statuses
        and all(status == "production" for status in statuses)
    )
    evidence_values = {
        str(item.get("evidence_status") or "") for item in family_results.values()
    }
    if evidence_values == {"discovery_only"}:
        evidence_status = "discovery_only"
    elif production_ready:
        evidence_status = "holdout_positive"
    elif "insufficient_validation" in evidence_values:
        evidence_status = "insufficient_validation"
    elif "validation_failed" in evidence_values:
        evidence_status = "validation_failed"
    else:
        evidence_status = next(iter(evidence_values), "discovery_only")
    return gates, evidence_status, production_ready


def _build_asset_layer(
    asset: str,
    specs: Sequence[Mapping[str, Any]],
    *,
    settings: Mapping[str, Any],
    schedules: Optional[Mapping[str, Any]],
    tick_root: Path | str,
    history_root: Path | str,
    payout_root: Path,
    resolved_payouts: Mapping[str, Any],
    payout_rate_override: Optional[float],
    feature: str,
    threshold_quantile: float,
    quiet_seconds: float,
    cooldown_seconds: float,
    discovery_end_day: str,
    synth_validation_days: Sequence[str],
    live_days: Optional[Sequence[str]],
    min_discovery_events: int,
    min_synth_validation_events: int,
    min_live_validation_events: int,
    min_live_validation_days: int,
    search_family_size: int,
    bootstrap_reps: int,
    bootstrap_block_seconds: float,
    policy: BlitzPolicy,
    created_at: str,
) -> Dict[str, Any]:
    lane = None
    for item in settings.get("lanes") or []:
        if isinstance(item, Mapping) and str(item.get("symbol")) == asset:
            lane = dict(item)
            break
    if lane is None:
        raise ValueError(f"asset {asset!r} not found in settings lanes")
    schedule = (schedules or {}).get(asset)
    if isinstance(lane.get("schedule"), Mapping) and schedule is None:
        raise ValueError(
            f"asset {asset!r} has a schedule; pass schedules={{asset: TradingSchedule}} "
            "from the tools/caller layer (engines.signal cannot import engines.market)"
        )

    payout_source = "override"
    payout_verified_live = False
    if payout_rate_override is None:
        payout_rate = float(resolved_payouts.get(asset, 0.86))
        if asset in resolved_payouts:
            asset_payout_dir = payout_root / asset
            payout_source = (
                "live_payout_log"
                if asset_payout_dir.is_dir() and any(asset_payout_dir.glob("*.jsonl"))
                else "model_manifest_metadata"
            )
            payout_verified_live = payout_source == "live_payout_log"
    else:
        payout_rate = float(payout_rate_override)
    payout_rate = float(payout_rate)
    lane_tradable = not bool(lane.get("collect_only", False))

    data = load_asset_replay_data(
        asset,
        tick_root=tick_root,
        history_root=history_root,
        bar_seconds=policy.bar_seconds,
    )
    syn = data.synthetic
    discovery_mask = syn.session_day <= str(discovery_end_day)
    fallback_values = {
        name: syn.features[name][discovery_mask]
        for name in PRICE_FEATURE_NAMES
        if name in syn.features
    }
    family_specs = [dict(item) for item in specs]
    if not family_specs:
        raise ValueError(f"v4 bundle requires at least one family spec for {asset!r}")
    families: List[Dict[str, Any]] = []
    family_scorecards: Dict[str, Dict[str, Any]] = {}
    family_thresholds: Dict[str, float] = {}
    seen_family_ids: set[str] = set()
    for spec in family_specs:
        spec_asset = str(spec.get("asset") or asset)
        if spec_asset != asset:
            raise ValueError(
                f"family spec asset {spec_asset!r} does not match layer asset {asset!r}"
            )
        feature_name = str(spec.get("feature") or feature or DEFAULT_FEATURE)
        if feature_name not in syn.features:
            raise ValueError(f"unknown feature: {feature_name}")
        operator = str(spec.get("operator") or ">=")
        direction = "low" if operator.startswith("<") else "high"
        quantile = float(spec.get("quantile", threshold_quantile))
        if not 0.0 < quantile < 1.0:
            raise ValueError(f"family {spec.get('family_id')!r} quantile must be in (0, 1)")
        discovery_values = syn.features[feature_name][discovery_mask]
        discovery_values = discovery_values[np.isfinite(discovery_values)]
        if len(discovery_values) == 0:
            raise ValueError(f"no finite {feature_name} values in discovery bars")
        threshold = float(
            np.quantile(
                discovery_values,
                quantile if direction == "high" else 1.0 - quantile,
            )
        )
        default_family_id = f"v4-{asset.lower()}-{feature_name}-{direction}"
        family_id = str(spec.get("family_id") or default_family_id).strip()
        if not family_id:
            raise ValueError("family_id must be non-empty")
        if family_id in seen_family_ids:
            raise ValueError(f"duplicate v4 family_id: {family_id!r}")
        seen_family_ids.add(family_id)
        side = str(spec.get("side") or ("PUT" if direction == "high" else "CALL")).upper()
        quiet = float(spec.get("quiet_seconds", quiet_seconds))
        cooldown = float(spec.get("cooldown_seconds", cooldown_seconds))
        description = str(
            spec.get("description") or f"Price-only {feature_name} {direction} setup."
        )
        family = {
            "family_id": family_id,
            "asset": asset,
            "active_id": lane.get("active_id"),
            "status": "watch",
            "side": side,
            "description": (
                f"{description} Discovery threshold {threshold:.12g} from synthetic "
                f"bars <= {discovery_end_day}."
            ),
            "setup": {
                "feature": feature_name,
                "operator": operator,
                "threshold": round(threshold, 12),
                "threshold_quantile": quantile,
                "direction": direction,
                "threshold_quantile_source": f"synthetic discovery bars <= {discovery_end_day}",
                "quiet_seconds": quiet,
                "cooldown_seconds": cooldown,
                "freshness_rule": (
                    "current bar feature meets threshold and no earlier qualifying bar "
                    f"within {quiet:.0f}s"
                ),
                "causal_signal": (
                    "bar close timestamp (bar_ts + 5s); entry after configured latency"
                ),
            },
            "vetoes": list(NO_TRADE_POLICY["reasons"]),
        }
        families.append(family)
        family_thresholds[family_id] = threshold

        # Base rule trades on synthetic for discovery-only calibration.
        base_syn = simulate_family_trades(
            syn,
            data.synthetic_ticks[0],
            data.synthetic_ticks[1],
            family,
            bundle=None,
            schedule=schedule,
            payout_rate=payout_rate,
            policy=policy,
            include_features=True,
        )["trades"]
        discovery_trades = [
            row
            for row in base_syn
            if str(row.get("session_day") or "") <= str(discovery_end_day)
        ]
        axes_doc = _derive_family_axes(
            spec,
            discovery_trades,
            fallback_values,
            setup_feature=feature_name,
            default_direction=direction,
        )
        calibration = _fit_probability_calibration(
            axes_doc["axes"],
            discovery_trades,
            prior_alpha=axes_doc["prior_alpha"],
            prior_beta=axes_doc["prior_beta"],
        )
        family_scorecards[family_id] = {
            "axes": axes_doc["axes"],
            "calibration": calibration,
        }

    primary_family = families[0]
    primary_family_id = str(primary_family["family_id"])
    primary_scorecard = family_scorecards[primary_family_id]
    scorecard = {
        "axes": primary_scorecard["axes"],
        "calibration": primary_scorecard["calibration"],
        "families": family_scorecards,
    }
    skeleton = _bundle_skeleton(
        asset=asset,
        active_id=lane.get("active_id"),
        payout_rate=payout_rate,
        payout_source=payout_source,
        payout_verified_live=payout_verified_live,
        lane_tradable=lane_tradable,
        families=families,
        scorecard=scorecard,
        bands=DEFAULT_EV_BANDS,
        created_at=created_at,
        assets=[asset],
    )
    simulation = simulate_bundle(
        skeleton,
        {asset: data},
        {asset: schedule},
        {asset: payout_rate},
        policy=policy,
        discovery_end_day=discovery_end_day,
        synth_validation_days=synth_validation_days,
        live_days=live_days,
        require_production_evidence=False,
        bootstrap_reps=bootstrap_reps,
        bootstrap_block_seconds=bootstrap_block_seconds,
    )
    family_results: Dict[str, Dict[str, Any]] = {}
    for family in families:
        family_id = str(family["family_id"])
        result = _gates_and_status(
            simulation,
            family_id,
            min_discovery_events=min_discovery_events,
            min_synth_validation_events=min_synth_validation_events,
            min_live_validation_events=min_live_validation_events,
            min_live_validation_days=min_live_validation_days,
            search_family_size=search_family_size,
            payout_verified_live=payout_verified_live,
            lane_tradable=lane_tradable,
        )
        sim_family = simulation["families"][family_id]
        admitted = sim_family["admitted"]
        discovery_ev = _finite(admitted["discovery"].get("expected_value"))
        synth_ev = _finite(admitted["validation_synth"].get("expected_value"))
        live_ev = _finite(admitted["validation_live"].get("expected_value"))
        positive_watch = bool(
            discovery_ev is not None
            and discovery_ev > 0
            and synth_ev is not None
            and synth_ev > 0
            and live_ev is not None
            and live_ev > 0
        )
        if result["production_ready"]:
            family["status"] = "production"
        elif positive_watch:
            family["status"] = "watch"
        else:
            family["status"] = "excluded"
        family_results[family_id] = {
            **result,
            "status": family["status"],
        }

    summary_by_family = {
        family_id: {
            "asset": sim.get("asset"),
            "family_id": sim.get("family_id"),
            "payout_rate": sim.get("payout_rate"),
            "split_definitions": sim.get("split_definitions"),
            "counters": sim.get("counters"),
            "setup": sim.get("setup"),
            "admitted": sim.get("admitted"),
        }
        for family_id, sim in simulation["families"].items()
    }
    best_example: Optional[Dict[str, Any]] = None
    example_trades: List[Dict[str, Any]] = []
    for family_id, sim in simulation["families"].items():
        rows = (
            sim["_split_admitted"]["discovery"]
            or sim["_split_setup"]["discovery"]
        )
        for row in rows:
            item = dict(row)
            item["family_id"] = family_id
            example_trades.append(item)
    if example_trades:
        chosen = max(
            example_trades,
            key=lambda row: (
                float((row.get("evaluation") or {}).get("score") or 0),
                float((row.get("evaluation") or {}).get("expected_value") or -99),
                str(row.get("signal_timestamp")),
            ),
        )
        chosen_family_id = str(chosen.get("family_id"))
        example_payload = {
            "schema_version": PLAYBOOK_V4_SCHEMA_VERSION,
            "bundle_id": BUNDLE_ID,
            "example_id": f"{chosen_family_id}-{chosen.get('signal_timestamp')}",
            "source": "synthetic_discovery_setup_trade",
            "asset": asset,
            "family_id": chosen_family_id,
            "payout_rate": payout_rate,
            "features": chosen.get("features") or {},
            "state": {
                "signal_timestamp": chosen.get("signal_timestamp"),
                "last_extreme_timestamp": chosen.get("previous_extreme_timestamp"),
                "last_entry_timestamp": None,
                "entry_allowed": True,
            },
            "recorded": {
                "session_day": chosen.get("session_day"),
                "feature_value": chosen.get("feature_value"),
                "entry_price": chosen.get("entry_price"),
                "exit_price": chosen.get("exit_price"),
                "outcome": chosen.get("outcome"),
                "net_return": chosen.get("net_return"),
            },
        }
        best_example = {
            "payload": example_payload,
            "score": float((chosen.get("evaluation") or {}).get("score") or 0),
            "expected_value": float(
                (chosen.get("evaluation") or {}).get("expected_value") or -99
            ),
            "signal_timestamp": str(chosen.get("signal_timestamp")),
        }

    gates, evidence_status, production_ready = _aggregate_family_results(
        family_results
    )
    return {
        "asset": asset,
        "active_id": lane.get("active_id"),
        "payout_rate": payout_rate,
        "payout_source": payout_source,
        "payout_verified_live": payout_verified_live,
        "lane_tradable": lane_tradable,
        "families": families,
        "family_scorecards": family_scorecards,
        "family_thresholds": family_thresholds,
        "family_results": family_results,
        "summary_by_family": summary_by_family,
        "data_tail": simulation.get("data_tail") or {},
        "best_example": best_example,
        "gates": gates,
        "evidence_status": evidence_status,
        "production_ready": production_ready,
        "primary_family_id": primary_family_id,
    }


def build_playbook_v4(
    *,
    bundle_dir: Path | str = DEFAULT_BUNDLE_DIR,
    report_dir: Path | str = DEFAULT_REPORT_DIR,
    settings_path: Path | str = "settings.json",
    tick_root: Path | str = "data/ticks",
    history_root: Path | str = "data/history/assets",
    assets: Optional[Sequence[str]] = None,
    asset: Optional[str] = None,
    feature: str = DEFAULT_FEATURE,
    threshold_quantile: float = DEFAULT_THRESHOLD_QUANTILE,
    quiet_seconds: float = DEFAULT_QUIET_SECONDS,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    discovery_end_day: str = DEFAULT_DISCOVERY_END_DAY,
    synth_validation_days: Sequence[str] = DEFAULT_SYNTH_VALIDATION_DAYS,
    live_days: Optional[Sequence[str]] = None,
    min_discovery_events: int = 50,
    min_synth_validation_events: int = 40,
    min_live_validation_events: int = 100,
    min_live_validation_days: int = 2,
    search_family_size: int = DEFAULT_SEARCH_FAMILY_SIZE,
    payout_rate: Optional[float] = None,
    bootstrap_reps: int = 500,
    bootstrap_block_seconds: float = DEFAULT_BOOTSTRAP_BLOCK_SECONDS,
    policy: BlitzPolicy = BlitzPolicy(),
    schedules: Optional[Mapping[str, Any]] = None,
    family_specs: Optional[Sequence[Mapping[str, Any]]] = None,
    asset_family_specs: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
    write: bool = True,
) -> Dict[str, Any]:
    """Build and freeze a discovery-calibrated v4 price-only bundle."""

    root = Path(".")
    settings_path = Path(settings_path)
    if not settings_path.is_absolute():
        settings_path = root / settings_path
    settings = _read_json(settings_path)
    if assets is not None:
        asset_list = [str(item) for item in assets]
    elif asset is not None:
        asset_list = [str(asset)]
    else:
        asset_list = [
            str(item.get("symbol"))
            for item in settings.get("lanes") or []
            if isinstance(item, Mapping) and str(item.get("symbol") or "").strip()
        ]
    if not asset_list:
        raise ValueError("no assets selected for v4 bundle")
    if len(set(asset_list)) != len(asset_list):
        raise ValueError("duplicate assets selected for v4 bundle")
    configured_lanes = {
        str(item.get("symbol"))
        for item in settings.get("lanes") or []
        if isinstance(item, Mapping)
    }
    missing = [symbol for symbol in asset_list if symbol not in configured_lanes]
    if missing:
        raise ValueError(f"assets not found in settings lanes: {missing}")

    from .v6_event_dataset import load_payout_rates

    payout_root = Path("data/payouts")
    model_root = Path("data/models")
    resolved_payouts = load_payout_rates(payout_root, model_root, default=0.86)
    created_at = _now_iso()

    selected_specs: Dict[str, List[Mapping[str, Any]]] = {}
    for symbol in asset_list:
        if asset_family_specs is not None and symbol in asset_family_specs:
            specs = [dict(item) for item in asset_family_specs[symbol]]
        elif family_specs is not None:
            specs = [dict(item) for item in family_specs]
            for item in specs:
                if not item.get("asset"):
                    item["asset"] = symbol
        else:
            specs = family_specs_for_asset(symbol)
        selected_specs[symbol] = specs

    layers: List[Dict[str, Any]] = []
    for symbol in asset_list:
        layers.append(
            _build_asset_layer(
                symbol,
                selected_specs[symbol],
                settings=settings,
                schedules=schedules,
                tick_root=tick_root,
                history_root=history_root,
                payout_root=payout_root,
                resolved_payouts=resolved_payouts,
                payout_rate_override=payout_rate,
                feature=feature,
                threshold_quantile=threshold_quantile,
                quiet_seconds=quiet_seconds,
                cooldown_seconds=cooldown_seconds,
                discovery_end_day=discovery_end_day,
                synth_validation_days=synth_validation_days,
                live_days=live_days,
                min_discovery_events=min_discovery_events,
                min_synth_validation_events=min_synth_validation_events,
                min_live_validation_events=min_live_validation_events,
                min_live_validation_days=min_live_validation_days,
                search_family_size=search_family_size,
                bootstrap_reps=bootstrap_reps,
                bootstrap_block_seconds=bootstrap_block_seconds,
                policy=policy,
                created_at=created_at,
            )
        )

    all_families: List[Dict[str, Any]] = []
    all_scorecards: Dict[str, Dict[str, Any]] = {}
    all_family_results: Dict[str, Dict[str, Any]] = {}
    all_family_thresholds: Dict[str, float] = {}
    summary_by_family: Dict[str, Dict[str, Any]] = {}
    data_tail: Dict[str, Any] = {}
    best_candidates: List[Dict[str, Any]] = []
    for layer in layers:
        all_families.extend(layer["families"])
        all_scorecards.update(layer["family_scorecards"])
        all_family_results.update(layer["family_results"])
        all_family_thresholds.update(layer["family_thresholds"])
        summary_by_family.update(layer["summary_by_family"])
        data_tail.update(layer["data_tail"])
        if layer.get("best_example"):
            best_candidates.append(layer["best_example"])
    primary_layer = layers[0]
    primary_family = all_families[0]
    primary_family_id = str(primary_family["family_id"])
    primary_asset = str(primary_layer["asset"])
    multi_asset = len(layers) > 1

    if multi_asset:
        payout_rate_field: Optional[float] = None
        payout_source = "per_asset"
        payout_verified_live = all(bool(layer["payout_verified_live"]) for layer in layers)
        lane_tradable = all(bool(layer["lane_tradable"]) for layer in layers)
    else:
        payout_rate_field = float(primary_layer["payout_rate"])
        payout_source = str(primary_layer["payout_source"])
        payout_verified_live = bool(primary_layer["payout_verified_live"])
        lane_tradable = bool(primary_layer["lane_tradable"])

    scorecard_for_skeleton = {
        "axes": primary_layer["family_scorecards"][primary_family_id]["axes"],
        "calibration": primary_layer["family_scorecards"][primary_family_id][
            "calibration"
        ],
        "families": all_scorecards,
    }
    skeleton = _bundle_skeleton(
        asset=primary_asset,
        active_id=primary_layer.get("active_id"),
        payout_rate=payout_rate_field,
        payout_source=payout_source,
        payout_verified_live=payout_verified_live,
        lane_tradable=lane_tradable,
        families=all_families,
        scorecard=scorecard_for_skeleton,
        bands=DEFAULT_EV_BANDS,
        created_at=created_at,
        assets=asset_list,
    )

    gates, evidence_status, production_ready = _aggregate_family_results(
        all_family_results
    )
    family_multiplicities = {
        fid: item["multiplicity"] for fid, item in all_family_results.items()
    }
    adjusted_values = [
        _finite(item.get("adjusted_p_value"))
        for item in family_multiplicities.values()
    ]
    live_p_values = [
        _finite(item.get("validation_live_p_value"))
        for item in family_multiplicities.values()
    ]
    multiplicity_summary = {
        "candidate_rules_scanned": int(search_family_size),
        "method": "Bonferroni upper bound over research rule scan",
        "families": family_multiplicities,
        "max_adjusted_p_value": max(
            [value for value in adjusted_values if value is not None],
            default=1.0,
        ),
        "min_live_p_value": min(
            [value for value in live_p_values if value is not None],
            default=1.0,
        ),
    }

    manifest = skeleton["manifest"]
    playbook = skeleton["playbook"]
    scorecard_doc = skeleton["scorecard"]
    playbook["families"] = all_families
    playbook["evidence_status"] = evidence_status
    playbook["production_ready"] = production_ready
    playbook["scope"]["assets_with_layers"] = asset_list
    playbook["scope"]["asset_count"] = len(asset_list)
    manifest["evidence_status"] = evidence_status
    manifest["production_ready"] = production_ready
    manifest["gates"] = gates
    manifest["multiplicity"] = multiplicity_summary
    manifest["assets"] = asset_list
    manifest["asset"] = "MULTI_ASSET" if multi_asset else primary_asset
    manifest["active_id"] = None if multi_asset else primary_layer.get("active_id")
    manifest["payout_rate"] = payout_rate_field
    manifest["payout_source"] = payout_source
    manifest["payout_verified_live"] = payout_verified_live
    manifest["lane_tradable"] = lane_tradable
    manifest["asset_layers"] = {
        str(layer["asset"]): {
            "active_id": layer.get("active_id"),
            "payout_rate": float(layer["payout_rate"]),
            "payout_source": layer["payout_source"],
            "payout_verified_live": bool(layer["payout_verified_live"]),
            "lane_tradable": bool(layer["lane_tradable"]),
            "gates": layer["gates"],
            "evidence_status": layer["evidence_status"],
            "production_ready": bool(layer["production_ready"]),
            "family_ids": [
                str(family["family_id"]) for family in layer["families"]
            ],
            "family_count": len(layer["families"]),
            "watch_family_ids": [
                str(family["family_id"])
                for family in layer["families"]
                if str(family.get("status")) in ("watch", "production")
            ],
            "data_tail": layer["data_tail"].get(layer["asset"]),
        }
        for layer in layers
    }
    manifest["families"] = {
        fid: {
            "asset": next(
                str(family["asset"])
                for family in all_families
                if str(family["family_id"]) == fid
            ),
            "status": item["status"],
            "evidence_status": item["evidence_status"],
            "gates": item["gates"],
            "multiplicity": item["multiplicity"],
            "setup": next(
                family["setup"]
                for family in all_families
                if str(family["family_id"]) == fid
            ),
        }
        for fid, item in all_family_results.items()
    }
    manifest["family_ids"] = [str(family["family_id"]) for family in all_families]
    manifest["family_count"] = len(all_families)
    manifest["validation"] = {
        fid: {
            "setup": sim["setup"],
            "admitted": sim["admitted"],
        }
        for fid, sim in summary_by_family.items()
    }
    manifest["promotion"] = {
        "status": "approved" if production_ready else "rejected",
        "note": (
            "Production remains disabled until forward validation, live payout "
            "verification, lane tradability, and multiple-testing-aware gates pass."
        ),
    }
    manifest["split"] = {
        "discovery_synthetic_days": f"<= {discovery_end_day}",
        "synth_validation_days": list(synth_validation_days),
        "live_days": list(live_days) if live_days is not None else "all_live",
    }
    manifest["assets_simulated"] = asset_list
    manifest["simulation_policy"] = policy.to_dict()
    manifest["data_tail"] = data_tail
    supplemental_assets = [
        symbol for symbol in asset_list if symbol in SUPPLEMENTAL_FAMILY_SPECS
    ]
    manifest["research"] = {
        "search_family_size": int(search_family_size),
        "supplemental_assets": supplemental_assets,
        "selection_note": (
            "Base six templates are applied to every asset; supplemental templates "
            "for assets with no base watch family were selected from a retrospective "
            "580-rule-per-asset price-only scan. All thresholds and calibration are "
            "fit on discovery only; watch/excluded status uses the validation splits. "
            "Because template selection was informed by the retrospective scan, this "
            "is research/demo-watch evidence only, not an independent holdout."
        ),
    }
    manifest["report"] = {
        "json": str(Path(report_dir) / "v4_playbook_scorecard_report.json"),
        "markdown": str(Path(report_dir) / "v4_playbook_scorecard_report.md"),
    }

    # Worked example from the highest-scoring admitted discovery trade across
    # all assets and families (or first setup trade if none admitted).
    if best_candidates:
        chosen_example = max(
            best_candidates,
            key=lambda item: (
                float(item.get("score") or 0),
                float(item.get("expected_value") or -99),
                str(item.get("signal_timestamp")),
            ),
        )
        example = dict(chosen_example["payload"])
        example_asset = str(example.get("asset") or primary_asset)
        example_family_id = str(example.get("family_id") or "")
        example_payout = float(
            next(
                layer["payout_rate"]
                for layer in layers
                if str(layer["asset"]) == example_asset
            )
        )
        example["payout_rate"] = example_payout
        example["evaluation"] = evaluate_v4_candidate(
            {
                "playbook": playbook,
                "scorecard": scorecard_doc,
                "bands": skeleton["bands"],
                "manifest": manifest,
            },
            example_family_id,
            example["features"],
            example_payout,
            state=example["state"],
            require_production_evidence=False,
        )
    else:
        example = {
            "schema_version": PLAYBOOK_V4_SCHEMA_VERSION,
            "bundle_id": BUNDLE_ID,
            "example_id": None,
            "source": "empty",
            "asset": primary_asset,
            "family_id": primary_family_id,
            "payout_rate": float(primary_layer["payout_rate"]),
            "features": {name: 0.0 for name in PRICE_FEATURE_NAMES},
            "state": {
                "signal_timestamp": 0.0,
                "last_extreme_timestamp": None,
                "last_entry_timestamp": None,
                "entry_allowed": False,
            },
            "recorded": None,
            "evaluation": {},
        }

    public_simulation = {
        "schema_version": "1.0.0",
        "policy": policy.to_dict(),
        "require_production_evidence": False,
        "data_tail": data_tail,
        "summary_by_family": summary_by_family,
    }
    family_summaries = {
        str(family["family_id"]): {
            "asset": str(family["asset"]),
            "family_id": str(family["family_id"]),
            "status": family["status"],
            "description": family.get("description"),
            "side": family.get("side"),
            "setup": family["setup"],
            "scorecard_axes": all_scorecards[str(family["family_id"])]["axes"],
            "calibration": all_scorecards[str(family["family_id"])]["calibration"],
            "gates": all_family_results[str(family["family_id"])]["gates"],
            "evidence_status": all_family_results[str(family["family_id"])][
                "evidence_status"
            ],
            "multiplicity": all_family_results[str(family["family_id"])][
                "multiplicity"
            ],
        }
        for family in all_families
    }
    asset_summaries = {
        str(layer["asset"]): {
            **manifest["asset_layers"][str(layer["asset"])],
            "families": [
                str(family["family_id"]) for family in layer["families"]
            ],
            "watch_families": [
                str(family["family_id"])
                for family in layer["families"]
                if str(family.get("status")) in ("watch", "production")
            ],
            "excluded_families": [
                str(family["family_id"])
                for family in layer["families"]
                if str(family.get("status")) == "excluded"
            ],
        }
        for layer in layers
    }
    report = {
        "schema_version": "1.0.0",
        "generated_at": _now_iso(),
        "bundle_dir": str(bundle_dir),
        "manifest": {
            key: manifest.get(key)
            for key in (
                "bundle_id",
                "schema_version",
                "asset",
                "assets",
                "active_id",
                "payout_rate",
                "payout_source",
                "payout_verified_live",
                "lane_tradable",
                "evidence_status",
                "production_ready",
                "gates",
                "multiplicity",
                "split",
                "data_tail",
                "research",
            )
        },
        "asset_summaries": asset_summaries,
        "family_summary": {
            "family_id": primary_family_id,
            "asset": primary_asset,
            "status": family_summaries[primary_family_id]["status"],
            "setup": family_summaries[primary_family_id]["setup"],
            "scorecard_axes": family_summaries[primary_family_id]["scorecard_axes"],
            "calibration": family_summaries[primary_family_id]["calibration"],
        },
        "family_summaries": family_summaries,
        "multiplicity": multiplicity_summary,
        "simulation": public_simulation,
        "honest_result": {
            "edge_status": "research_watch_only",
            "production_ready": production_ready,
            "summary": (
                f"Across {len(asset_list)} assets, price-only v4 setup families are "
                "retrospective watch candidates; live support is tiny, bootstrap CIs "
                "cross zero, multiplicity adjustment fails, and payouts are not "
                "live-verified for several assets. Demo-only watch trading may "
                "collect forward outcomes; keep out of production trading."
            ),
        },
    }
    if write:
        bundle_path = Path(bundle_dir)
        bundle_path.mkdir(parents=True, exist_ok=True)
        _write_json(bundle_path / "playbook.json", playbook)
        _write_json(bundle_path / "scorecard.json", scorecard_doc)
        _write_json(bundle_path / "bands.json", skeleton["bands"])
        _write_json(bundle_path / "examples" / "worked_example.json", example)
        files = {
            "playbook.json": _sha256(bundle_path / "playbook.json"),
            "scorecard.json": _sha256(bundle_path / "scorecard.json"),
            "bands.json": _sha256(bundle_path / "bands.json"),
            "examples/worked_example.json": _sha256(
                bundle_path / "examples" / "worked_example.json"
            ),
        }
        manifest["files"] = files
        _write_json(bundle_path / "manifest.json", manifest)
        report_path = Path(report_dir)
        report_path.mkdir(parents=True, exist_ok=True)
        _write_json(report_path / "v4_playbook_scorecard_report.json", report)
        (report_path / "v4_playbook_scorecard_report.md").write_text(
            _report_markdown(report), encoding="utf-8"
        )
    return {
        "bundle_dir": str(bundle_dir),
        "report_dir": str(report_dir),
        "asset": manifest["asset"],
        "assets": asset_list,
        "asset_layers": {
            str(layer["asset"]): {
                "evidence_status": layer["evidence_status"],
                "production_ready": bool(layer["production_ready"]),
                "watch_family_ids": manifest["asset_layers"][str(layer["asset"])][
                    "watch_family_ids"
                ],
                "family_ids": manifest["asset_layers"][str(layer["asset"])][
                    "family_ids"
                ],
                "gates": layer["gates"],
            }
            for layer in layers
        },
        "evidence_status": evidence_status,
        "production_ready": production_ready,
        "family_id": primary_family_id,
        "family_status": primary_family["status"],
        "family_count": len(all_families),
        "family_ids": [str(family["family_id"]) for family in all_families],
        "families": {
            fid: {
                "asset": manifest["families"][fid]["asset"],
                "status": item["status"],
                "evidence_status": item["evidence_status"],
                "gates": item["gates"],
                "multiplicity": item["multiplicity"],
                "threshold": round(all_family_thresholds.get(fid, 0.0), 12),
            }
            for fid, item in all_family_results.items()
        },
        "gates": gates,
        "multiplicity": multiplicity_summary,
        "threshold": round(all_family_thresholds.get(primary_family_id, 0.0), 12),
        "report": report,
    }


def simulate_bundle_from_settings(
    bundle_dir: Path | str = DEFAULT_BUNDLE_DIR,
    *,
    report_dir: Path | str = DEFAULT_REPORT_DIR,
    settings_path: Path | str = "settings.json",
    tick_root: Path | str = "data/ticks",
    history_root: Path | str = "data/history/assets",
    discovery_end_day: str = DEFAULT_DISCOVERY_END_DAY,
    synth_validation_days: Sequence[str] = DEFAULT_SYNTH_VALIDATION_DAYS,
    live_days: Optional[Sequence[str]] = None,
    require_production_evidence: bool = False,
    bootstrap_reps: int = DEFAULT_BOOTSTRAP_REPS,
    bootstrap_block_seconds: float = DEFAULT_BOOTSTRAP_BLOCK_SECONDS,
    schedules: Optional[Mapping[str, Any]] = None,
    write: bool = True,
) -> Dict[str, Any]:
    """Re-run exact simulation against a frozen bundle and write a report."""

    bundle = load_bundle(bundle_dir)
    verification = verify_bundle(bundle_dir)
    if not verification.get("ok"):
        raise ValueError(f"bundle failed verification: {verification.get('issues')}")
    manifest = bundle["manifest"]
    asset_layers = manifest.get("asset_layers") or {}
    if manifest.get("assets"):
        assets = [str(item) for item in manifest["assets"]]
    elif asset_layers:
        assets = [str(item) for item in asset_layers.keys()]
    else:
        assets = [str(manifest.get("asset") or DEFAULT_ASSET)]
    settings = _read_json(Path(settings_path))
    policy = BlitzPolicy(**(manifest.get("simulation_policy") or {}))

    merged_families: Dict[str, Any] = {}
    merged_data_tail: Dict[str, Any] = {}
    manifest_payload_rate = manifest.get("payout_rate")
    for symbol in assets:
        lane = None
        for item in settings.get("lanes") or []:
            if isinstance(item, Mapping) and str(item.get("symbol")) == symbol:
                lane = dict(item)
                break
        if lane is None:
            raise ValueError(f"asset {symbol!r} not found in settings lanes")
        schedule = (schedules or {}).get(symbol)
        if isinstance(lane.get("schedule"), Mapping) and schedule is None:
            raise ValueError(
                f"asset {symbol!r} has a schedule; pass schedules={{asset: TradingSchedule}} "
                "from the tools/caller layer (engines.signal cannot import engines.market)"
            )
        layer = asset_layers.get(symbol) or {}
        payout_rate = float(
            layer.get("payout_rate")
            if layer.get("payout_rate") is not None
            else (manifest_payload_rate if manifest_payload_rate is not None else 0.85)
        )
        data = load_asset_replay_data(
            symbol,
            tick_root=tick_root,
            history_root=history_root,
            bar_seconds=policy.bar_seconds,
        )
        simulation = simulate_bundle(
            bundle,
            {symbol: data},
            {symbol: schedule},
            {symbol: payout_rate},
            policy=policy,
            discovery_end_day=discovery_end_day,
            synth_validation_days=synth_validation_days,
            live_days=live_days,
            require_production_evidence=require_production_evidence,
            bootstrap_reps=bootstrap_reps,
            bootstrap_block_seconds=bootstrap_block_seconds,
        )
        merged_families.update(simulation.get("families") or {})
        merged_data_tail.update(simulation.get("data_tail") or {})

    family_ids = [
        str(item.get("family_id"))
        for item in (bundle.get("playbook") or {}).get("families") or []
        if isinstance(item, Mapping)
    ]
    public_simulation = {
        "schema_version": "1.0.0",
        "policy": policy.to_dict(),
        "require_production_evidence": bool(require_production_evidence),
        "data_tail": merged_data_tail,
        "summary_by_family": {
            family_id: {
                "asset": sim.get("asset"),
                "family_id": sim.get("family_id"),
                "payout_rate": sim.get("payout_rate"),
                "split_definitions": sim.get("split_definitions"),
                "counters": sim.get("counters"),
                "setup": sim.get("setup"),
                "admitted": sim.get("admitted"),
            }
            for family_id, sim in merged_families.items()
        },
    }
    bundle_families = {
        str(item.get("family_id")): item
        for item in (bundle.get("playbook") or {}).get("families") or []
        if isinstance(item, Mapping)
    }
    bundle_scorecards = (bundle.get("scorecard") or {}).get("families") or {}
    family_summaries = {
        fid: {
            "asset": (bundle_families.get(fid) or {}).get("asset"),
            "family_id": fid,
            "status": (bundle_families.get(fid) or {}).get("status"),
            "description": (bundle_families.get(fid) or {}).get("description"),
            "side": (bundle_families.get(fid) or {}).get("side"),
            "setup": (bundle_families.get(fid) or {}).get("setup") or {},
            "scorecard_axes": (bundle_scorecards.get(fid) or {}).get("axes")
            or (
                (bundle.get("scorecard") or {}).get("axes")
                if len(bundle_families) <= 1
                else []
            ),
            "calibration": (bundle_scorecards.get(fid) or {}).get("calibration")
            or (
                (bundle.get("scorecard") or {}).get("calibration")
                if len(bundle_families) <= 1
                else {}
            ),
        }
        for fid in family_ids
    }
    asset_summaries = {
        symbol: {
            **(asset_layers.get(symbol) or {}),
            "families": [
                fid
                for fid in family_ids
                if str((bundle_families.get(fid) or {}).get("asset")) == symbol
            ],
        }
        for symbol in assets
    }
    report = {
        "schema_version": "1.0.0",
        "generated_at": _now_iso(),
        "bundle_dir": str(bundle_dir),
        "manifest": {
            key: manifest.get(key)
            for key in (
                "bundle_id",
                "schema_version",
                "asset",
                "assets",
                "active_id",
                "payout_rate",
                "payout_source",
                "payout_verified_live",
                "lane_tradable",
                "evidence_status",
                "production_ready",
                "gates",
                "multiplicity",
                "split",
                "data_tail",
                "research",
            )
        },
        "asset_summaries": asset_summaries,
        "family_summary": {
            "family_id": family_ids[0] if family_ids else None,
            "asset": (bundle_families.get(family_ids[0]) or {}).get("asset")
            if family_ids
            else None,
            "status": family_summaries.get(family_ids[0] if family_ids else "", {}).get(
                "status"
            ),
            "setup": family_summaries.get(family_ids[0] if family_ids else "", {}).get(
                "setup"
            )
            or {},
            "scorecard_axes": (bundle.get("scorecard") or {}).get("axes"),
            "calibration": (bundle.get("scorecard") or {}).get("calibration"),
        },
        "family_summaries": family_summaries,
        "multiplicity": manifest.get("multiplicity") or {},
        "simulation": public_simulation,
        "honest_result": {
            "edge_status": (
                "research_watch_only"
                if manifest.get("evidence_status") != "holdout_positive"
                else "holdout_positive"
            ),
            "production_ready": bool(manifest.get("production_ready")),
            "summary": (
                "Replay report for frozen v4 bundle; production/live remains fail-closed."
            ),
        },
    }
    if write:
        report_path = Path(report_dir)
        report_path.mkdir(parents=True, exist_ok=True)
        _write_json(report_path / "v4_playbook_scorecard_report.json", report)
        (report_path / "v4_playbook_scorecard_report.md").write_text(
            _report_markdown(report), encoding="utf-8"
        )
    return {
        "bundle_dir": str(bundle_dir),
        "report_dir": str(report_dir),
        "asset": manifest.get("asset"),
        "assets": assets,
        "evidence_status": manifest.get("evidence_status"),
        "production_ready": bool(manifest.get("production_ready")),
        "family_id": family_ids[0] if family_ids else None,
        "family_ids": family_ids,
        "simulation": public_simulation,
        "multiple_testing": manifest.get("multiplicity") or {},
    }


__all__ = [
    "BANDS_V4_SCHEMA_VERSION",
    "BlitzPolicy",
    "BUNDLE_ID",
    "DEFAULT_EV_BANDS",
    "DEFAULT_FAMILY_SPECS",
    "SUPPLEMENTAL_FAMILY_SPECS",
    "AssetReplayData",
    "PriceSeries",
    "PRICE_FEATURE_NAMES",
    "PRICE_FEATURE_SCHEMA_VERSION",
    "PRICE_LABEL_CONTRACT_VERSION",
    "PLAYBOOK_V4_SCHEMA_VERSION",
    "SCORECARD_V4_SCHEMA_VERSION",
    "build_playbook_v4",
    "classify_ev_band",
    "compute_price_features",
    "evaluate_v4_candidate",
    "explain_bundle_candidate",
    "family_specs_for_asset",
    "feature_row",
    "load_asset_replay_data",
    "load_bundle",
    "load_price_series",
    "load_ticks",
    "resolve_tick_trade",
    "score_v4_features",
    "simulate_bundle",
    "simulate_bundle_from_settings",
    "simulate_family_trades",
    "verify_bundle",
]
