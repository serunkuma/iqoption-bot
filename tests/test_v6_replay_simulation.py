"""V6 all-source tick replay and stub simulation tests."""

from __future__ import annotations

import csv
import json
import math
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from engines.signal.event_driven.playbook_v3 import evaluate_playbook, verify_bundle
from engines.signal.event_driven.tick_walk import summarize_tick_walk
from engines.signal.event_driven.v6_features import extract_v6_features
from engines.signal.event_driven.v6_simulation import (
    SimulationPolicy,
    _select_best,
    build_stub_variant_bundle,
    evaluate_split,
    feature_columns,
    fit_scorecard_df,
    screen_features_df,
    score_frame_with_bundle,
    select_axes_from_screening,
)
from engines.signal.event_driven.v6_tick_replay import (
    LIVE_PROVENANCE,
    SYNTHETIC_PROVENANCE,
    ReplayPolicy,
    SeriesTickResolver,
    StubReplayState,
    _walk_side_payload,
    _walk_summary_stats,
    build_replay_dataset,
    load_replay_frame,
    load_source_series,
    resolve_history_name,
)


def _ts(day: int, minute: float = 0.0) -> float:
    return datetime(2026, 12, day, 0, 0, tzinfo=timezone.utc).timestamp() + minute * 60.0


def _make_tick_rows(start_ts: float, minutes: int, *, step: float = 1.0) -> list[tuple[float, float]]:
    rows = []
    total = int(minutes * 60 / step)
    for index in range(total):
        ts = start_ts + index * step
        # Enough movement for positive ATR/profile ranges.
        price = 100.0 + 0.5 * math.sin(index / 10.0) + 0.03 * index
        rows.append((ts, price))
    return rows


def _write_live_csv(path: Path, rows: list[tuple[float, float]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["received_at_ms", "price", "bid", "ask", "sequence", "provenance"])
        for index, (ts, price) in enumerate(rows):
            writer.writerow([int(round(ts * 1000)), price, price, price, index + 1, "live"])


def _state_events(times, prices, *, schedule=None, resolver=None):
    policy = ReplayPolicy(
        cadence_seconds=60.0,
        freshness_seconds=5.0,
        min_spacing_seconds=60.0,
        recent_ticks=300,
        chunk_rows=500,
    )
    state = StubReplayState(
        symbol="US2000_N",
        provenance=LIVE_PROVENANCE,
        min_tick_size=0.01,
        schedule=schedule,
        policy=policy,
        payout_rate=0.86,
        auxiliary=False,
        active_catalog=True,
        resolver=resolver,
    )
    emitted = []
    for index, (ts, price) in enumerate(zip(times, prices)):
        rows = state.on_tick(float(ts), float(price), index + 1)
        if rows:
            emitted.extend((index, dict(row)) for row in rows)
    return emitted


class V6TickReplayTest(unittest.TestCase):
    def test_walk_helper_parity_with_tick_walk(self) -> None:
        rows = _make_tick_rows(_ts(17, 0.0), 4, step=2.0)
        from engines.data.candles import PriceTick

        ticks = [PriceTick(ts, price, i + 1) for i, (ts, price) in enumerate(rows)]
        trigger = rows[-10][0]
        recent = [tick for tick in ticks if tick.timestamp <= trigger]
        points = [(tick.timestamp, tick.price) for tick in recent if tick.timestamp >= trigger - 210]
        for side in (1, -1):
            stats = _walk_summary_stats(
                points, trigger_time=trigger, atr3=0.2, atr7=0.25, window_seconds=180.0
            )
            fast = _walk_side_payload(stats, side)
            slow = summarize_tick_walk(
                recent, trigger_time=trigger, side=side, atr3=0.2, atr7=0.25, window_seconds=180.0
            )
            for key in (
                "available",
                "tick_count",
                "start_price",
                "end_price",
                "net_move_points",
                "high",
                "low",
                "range",
                "range_position",
                "trend_persistence",
                "trend_label",
                "up_segments",
                "down_segments",
                "final_30s_impulse_points",
                "max_favorable_excursion_points",
                "max_adverse_excursion_points",
                "aligned_with_side",
                "against_side",
            ):
                self.assertEqual(slow.get(key), fast.get(key), f"side={side} key={key}")

    def test_stub_replay_is_deterministic_and_causal(self) -> None:
        rows = _make_tick_rows(_ts(17, 0.0), 14, step=1.0)
        times = [row[0] for row in rows]
        prices = [row[1] for row in rows]
        full = _state_events(times, prices)
        repeat = _state_events(times, prices)
        self.assertGreater(len(full), 5)
        self.assertEqual(
            [(i, r["candidate_id"], r["timestamp"], r["outcome"]) for i, r in full],
            [(i, r["candidate_id"], r["timestamp"], r["outcome"]) for i, r in repeat],
        )
        # Every event is emitted once with a CALL/PUT pair in one group.
        by_group = {}
        for _index, row in full:
            by_group.setdefault(row["event_group_id"], []).append(row["direction"])
        for group, directions in by_group.items():
            self.assertEqual(sorted(directions), ["CALL", "PUT"], group)
        # Prefix replay: events before cutoff are identical to full replay.
        cutoff = _ts(17, 0.0) + 8 * 60 + 30
        prefix_rows = [row for row in rows if row[0] < cutoff]
        prefix = _state_events([r[0] for r in prefix_rows], [r[1] for r in prefix_rows])
        full_early = [(i, r) for i, r in full if r["timestamp"] <= prefix_rows[-1][0]]
        self.assertEqual(
            [(r["candidate_id"], r["timestamp"]) for _, r in prefix],
            [(r["candidate_id"], r["timestamp"]) for _, r in full_early],
        )
        # Mutating future ticks must not change earlier emitted event features.
        mutated_prices = list(prices)
        for idx, (ts, _price) in enumerate(rows):
            if ts > cutoff:
                mutated_prices[idx] = prices[idx] + 5.0
        mutated = _state_events(times, mutated_prices)
        early_mutated = [(r["candidate_id"], r["timestamp"]) for _, r in mutated if r["timestamp"] <= cutoff]
        early_full = [(r["candidate_id"], r["timestamp"]) for _, r in full if r["timestamp"] <= cutoff]
        self.assertEqual(early_full, early_mutated)

    def test_loader_maps_history_names_and_writes_parquet(self) -> None:
        rows = _make_tick_rows(_ts(18, 0.0), 12, step=1.0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_live_csv(root / "ticks" / "US2000_N" / "2026-12-18.csv", rows)
            history = root / "history" / "assets" / "COFFEE-OTC"
            history.mkdir(parents=True)
            (root / "history" / "assets" / "HONGKONG33_N").mkdir(parents=True)
            _write_live_csv(history / "synthetic-5s-ticks.csv", rows)
            self.assertEqual("COFFEE-OTC", resolve_history_name("COFFEE_OTC", root / "history" / "assets"))
            self.assertEqual("HONGKONG33_N", resolve_history_name("HK33_N", root / "history" / "assets"))
            out = root / "replay"
            manifest = build_replay_dataset(
                output_dir=out,
                tick_root=root / "ticks",
                history_root=root / "history" / "assets",
                active_symbols=["US2000_N", "COFFEE_OTC"],
                auxiliary_symbols=[],
                include_auxiliary=False,
                sources=[LIVE_PROVENANCE, SYNTHETIC_PROVENANCE],
                compute_hashes=False,
                workers=1,
                policy=ReplayPolicy(recent_ticks=300, chunk_rows=200),
            )
            self.assertEqual(2, manifest["totals"]["assets"])
            self.assertGreater(manifest["totals"]["events"], 0)
            frame = load_replay_frame(out)
            self.assertGreater(len(frame), 0)
            self.assertTrue({"US2000_N", "COFFEE_OTC"}.issubset(set(frame["asset"])))
            self.assertEqual({LIVE_PROVENANCE, SYNTHETIC_PROVENANCE}, set(frame["provenance"]))
            # Feature warehouse excludes provenance/asset/outcome metadata.
            cols = feature_columns(frame)
            self.assertNotIn("asset", cols)
            self.assertNotIn("provenance", cols)
            self.assertNotIn("outcome", cols)
            self.assertIn("walk_against_side", cols)

    def test_synthetic_ohlc_verification(self) -> None:
        from engines.signal.event_driven.v6_tick_replay import verify_synthetic_ohlc

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "history" / "assets"
            asset = root / "US2000_N"
            asset.mkdir(parents=True)
            base = _ts(17, 0.0)
            candle = asset / "candles-5s.csv"
            candle.write_text(
                "start,end,open,high,low,close,volume,size,candle_id,asset,provenance\n"
                f"{int(base)},{int(base + 5)},100,101,99,100.5,0,5,1,US2000:N,broker_seed\n"
                f"{int(base + 5)},{int(base + 10)},100.5,102,100,101.5,0,5,2,US2000:N,broker_seed\n",
                encoding="utf-8",
            )
            _write_live_csv(
                asset / "synthetic-5s-ticks.csv",
                [
                    (base + 0.4, 100.0),
                    (base + 2.0, 101.0),
                    (base + 3.0, 99.0),
                    (base + 5.0, 100.5),
                    (base + 5.4, 100.5),
                    (base + 7.0, 102.0),
                    (base + 8.0, 100.0),
                    (base + 10.0, 101.5),
                ],
            )
            report = verify_synthetic_ohlc(root, ["US2000_N"])
            self.assertEqual("ok", report["symbols"]["US2000_N"]["status"])
            self.assertEqual(2, report["totals"]["bars_checked"])
            self.assertEqual(2, report["totals"]["bars_matched"])
            self.assertEqual(0, report["totals"]["bars_mismatched"])


class V6RuleStatusAndNeutralityTest(unittest.TestCase):
    def _bundle(self, veto_status: str | None):
        scorecard = {
            "total_max_points": 1,
            "axes": [
                {
                    "axis": "context",
                    "feature": "x",
                    "thresholds": [0.5],
                    "bins": [{"points": 0}, {"points": 1}],
                    "missing_points": 0,
                }
            ],
            "calibration": {
                "base_win_rate": 0.5,
                "total_to_probability": {"0": 0.5, "1": 0.8},
            },
        }
        rules = []
        if veto_status:
            rules.append(
                {
                    "rule_id": "r1",
                    "status": veto_status,
                    "condition": {"feature": "x", "op": ">=", "threshold": 1.0},
                }
            )
        playbook = {"setup_rules": [], "veto_rules": rules}
        bands = {
            "bands": [
                {"id": "ev_negative", "min_expected_value": -1.0, "admission": "deny", "cap": 1.0},
                {"id": "ev_positive_low", "min_expected_value": 0.0, "admission": "allow", "cap": 1.0},
            ]
        }
        return {"manifest": {}, "playbook": playbook, "scorecard": scorecard, "bands": bands}

    def test_excluded_veto_never_vetoes_and_production_does(self) -> None:
        features = {"x": 1.0}
        excluded = self._bundle("excluded")
        result = evaluate_playbook(
            excluded["playbook"], excluded["scorecard"], excluded["bands"]["bands"], features, 0.86
        )
        self.assertEqual("allow", result["admission"])
        production = self._bundle("production")
        result = evaluate_playbook(
            production["playbook"], production["scorecard"], production["bands"]["bands"], features, 0.86
        )
        self.assertEqual("deny", result["admission"])
        self.assertTrue(result["vetoed"])

    def test_scoring_is_asset_and_provenance_neutral(self) -> None:
        bundle = self._bundle(None)
        base = {
            "provenance": LIVE_PROVENANCE,
            "session_day": "2026-12-18",
            "timestamp": _ts(18, 1.0),
            "event_group_id": "g1",
            "candidate_id": "g1:CALL",
            "family_id": "f",
            "payout_rate": 0.86,
            "outcome": "win",
            "net_return": 0.86,
            "auxiliary": False,
            "active_catalog": True,
            "direction": "CALL",
            "direction_code": 1,
            "x": 1.0,
        }
        rows = [
            dict(base, asset="US2000_N"),
            dict(base, asset="COFFEE_OTC"),
            dict(base, asset="US2000_N", provenance="synthetic_5s", session_day="2026-12-16"),
        ]
        scored = score_frame_with_bundle(pd.DataFrame(rows), bundle)
        self.assertEqual(3, len(scored))
        self.assertTrue((scored["score"] == 1).all())
        self.assertTrue((scored["expected_value"] > 0).all())
        self.assertEqual(1, len(set(scored["expected_value"].tolist())))


def _sim_rows(
    *,
    asset: str,
    provenance: str,
    day: str,
    count: int,
    start_ts: float,
    active: bool = True,
    auxiliary: bool = False,
    outcome_rule: str = "alternate",
):
    rows = []
    for i in range(count):
        ts = start_ts + i * 60.0
        gid = f"{provenance}:{asset}:{day}:{start_ts}:{i}"
        call_win = (i % 2 == 0) if outcome_rule == "alternate" else True
        for direction, side, win in (
            ("CALL", 1, call_win),
            ("PUT", -1, not call_win),
        ):
            outcome = "win" if win else "loss"
            net = 0.86 if win else -1.0
            x = 10.0 if win else 0.0
            rows.append(
                {
                    "asset": asset,
                    "provenance": provenance,
                    "session_day": day,
                    "timestamp": ts,
                    "minute_index": i,
                    "event_group_id": gid,
                    "candidate_id": f"{gid}:{direction}",
                    "family_id": "stub-inside-ranged",
                    "payout_rate": 0.86,
                    "outcome": outcome,
                    "label_source": "tick_proxy",
                    "net_return": net,
                    "label_price": None,
                    "label_timestamp": None,
                    "label_expiry": None,
                    "proxy_outcome": outcome,
                    "proxy_missing": False,
                    "direction": direction,
                    "direction_code": side,
                    "reading": "rotation",
                    "event_id": 3,
                    "trigger_level": "poc_3",
                    "entry_price": 100.0,
                    "auxiliary": auxiliary,
                    "active_catalog": active,
                    "pip_size": 1.0,
                    "label_contract_version": "v6.0.0",
                    "feature_schema_version": "v6.0.0",
                    "x": x,
                }
            )
    return rows


class V6SimulationTest(unittest.TestCase):
    def test_screen_and_scorecard_build_and_event_selection(self) -> None:
        rows = []
        for asset in ("AAA", "BBB", "CCC"):
            rows.extend(
                _sim_rows(
                    asset=asset,
                    provenance=SYNTHETIC_PROVENANCE,
                    day="2026-12-17",
                    count=40,
                    start_ts=_ts(17, 0.0),
                )
            )
        df = pd.DataFrame(rows)
        policy = SimulationPolicy(
            min_support=20,
            min_class=5,
            min_block_support=10,
            min_block_class=3,
            n_blocks=3,
            min_blocks_same_sign=2,
            min_asset_support=20,
            min_asset_class=5,
            min_assets_considered=2,
            min_asset_same_sign_ratio=0.5,
            fdr_alpha=0.5,
            bootstrap_reps=20,
            min_validation_events=10,
            min_selected_validation_events=5,
            min_validation_events_per_asset=10,
            min_sufficient_assets=2,
        )
        screening = screen_features_df(
            df.assign(_weight=1.0), feature_names=["x"], policy=policy
        )
        self.assertTrue(screening)
        self.assertTrue(screening[0]["stable"])
        axes = select_axes_from_screening(screening, min_abs_effect=0.005)
        self.assertEqual(1, len(axes))
        scorecard = fit_scorecard_df(df.assign(_weight=1.0), axes, policy=policy, bundle_id="test")
        self.assertEqual(3, scorecard["total_max_points"])
        probs = scorecard["calibration"]["total_to_probability"]
        self.assertGreater(float(probs["3"]), float(probs["0"]))
        bundle = {
            "manifest": {"production_ready": False},
            "playbook": {"setup_rules": [], "veto_rules": []},
            "scorecard": scorecard,
            "bands": {"bands": self._bands()},
        }
        scored = score_frame_with_bundle(df, bundle)
        selected = _select_best(scored[scored["complete_event"]])
        self.assertEqual(120, len(selected))
        self.assertTrue((selected["admission"] == "allow").all())
        # One selected arm per event.
        self.assertEqual(selected["event_group_id"].nunique(), len(selected))
        summary = evaluate_split(
            scored, label="test", policy=policy, seed_prefix="t", per_asset=True
        )
        self.assertEqual(120, summary["complete_events"])
        self.assertEqual(120, summary["selected_events"])
        self.assertGreater(summary["selected_per_event"]["ev_mean"], 0.0)
        self.assertEqual(0.5, summary["base_arms"]["win_rate"])
        self.assertEqual(1.0, summary["selected_per_event"]["win_rate"])
        self.assertEqual(240, summary["base_arms"]["arms"])

    @staticmethod
    def _bands():
        return [
            {"id": "ev_negative", "min_expected_value": -1.0, "admission": "deny", "cap": 1.0},
            {"id": "ev_positive_low", "min_expected_value": 0.0, "admission": "allow", "cap": 1.0},
        ]

    def test_build_variant_bundle_freeze_verify_and_validation_gate(self) -> None:
        rows = []
        assets = ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")
        for asset in assets:
            rows.extend(
                _sim_rows(
                    asset=asset,
                    provenance=SYNTHETIC_PROVENANCE,
                    day="2026-12-17",
                    count=30,
                    start_ts=_ts(17, 0.0),
                )
            )
            rows.extend(
                _sim_rows(
                    asset=asset,
                    provenance=LIVE_PROVENANCE,
                    day="2026-12-18",
                    count=10,
                    start_ts=_ts(18, 0.0),
                )
            )
        df = pd.DataFrame(rows)
        policy = SimulationPolicy(
            min_support=20,
            min_class=5,
            min_block_support=10,
            min_block_class=3,
            n_blocks=3,
            min_blocks_same_sign=2,
            min_asset_support=20,
            min_asset_class=5,
            min_assets_considered=4,
            min_asset_same_sign_ratio=0.5,
            fdr_alpha=0.5,
            bootstrap_reps=20,
            min_validation_events=30,
            min_selected_validation_events=10,
            min_validation_events_per_asset=5,
            min_sufficient_assets=6,
            min_positive_assets=1,
            auc_gate=0.55,
            rule_min_support=10,
            rule_min_events=5,
            rule_min_validation_events=5,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = build_stub_variant_bundle(
                df,
                variant="A",
                bundle_dir=root / "bundle",
                report_dir=root / "report",
                policy=policy,
                source_dataset={"replay_rows": len(df)},
            )
            self.assertEqual("holdout_positive", result["evidence_status"])
            self.assertTrue(result["production_ready"])
            verified = verify_bundle(root / "bundle")
            self.assertTrue(verified["ok"], verified["issues"])
            manifest = json.loads((root / "bundle" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual("3.0.0", manifest["schema_version"])
            self.assertEqual("v6.0.0", manifest["feature_schema_version"])
            self.assertTrue(manifest["files"])

    def test_variant_b_discovery_uses_live_pre_holdout_and_holds_out_dec18(self) -> None:
        rows = []
        assets = ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")
        for asset in assets:
            rows.extend(
                _sim_rows(
                    asset=asset,
                    provenance=SYNTHETIC_PROVENANCE,
                    day="2026-12-15",
                    count=20,
                    start_ts=_ts(15, 0.0),
                )
            )
            rows.extend(
                _sim_rows(
                    asset=asset,
                    provenance=LIVE_PROVENANCE,
                    day="2026-12-17",
                    count=10,
                    start_ts=_ts(17, 0.0),
                )
            )
            rows.extend(
                _sim_rows(
                    asset=asset,
                    provenance=LIVE_PROVENANCE,
                    day="2026-12-18",
                    count=8,
                    start_ts=_ts(18, 0.0),
                )
            )
        df = pd.DataFrame(rows)
        policy = SimulationPolicy(
            min_support=20,
            min_class=5,
            min_block_support=10,
            min_block_class=3,
            n_blocks=3,
            min_blocks_same_sign=2,
            min_asset_support=20,
            min_asset_class=5,
            min_assets_considered=4,
            min_asset_same_sign_ratio=0.5,
            min_source_support=20,
            min_source_class=5,
            fdr_alpha=0.5,
            bootstrap_reps=20,
            min_validation_events=20,
            min_selected_validation_events=10,
            min_validation_events_per_asset=5,
            min_sufficient_assets=6,
            rule_min_support=10,
            rule_min_events=5,
            rule_min_validation_events=5,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = build_stub_variant_bundle(
                df,
                variant="B",
                bundle_dir=root / "bundle",
                report_dir=root / "report",
                policy=policy,
                source_dataset={"replay_rows": len(df)},
            )
            primary = result["validation"]
            self.assertEqual(48, primary["complete_events"])
            self.assertEqual("holdout_positive", result["evidence_status"])
            # Discovery counts exclude live Dec 18.
            counts = result["manifest"]["counts"]
            self.assertEqual(6 * 20 * 2 + 6 * 10 * 2, counts["discovery_arms"])


if __name__ == "__main__":
    unittest.main()
