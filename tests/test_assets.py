"""Tests for the asset registry and catalogue extraction."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from components.receiver import load_asset_names
from engines.market.assets import AssetInfo, AssetRegistry, match_score, names_match
from tools.history_data.catalogue import (
    catalogue_family,
    find_catalogues,
    select_catalogue,
)


def frame(payload: dict, direction: str = "in") -> dict:
    return {
        "kind": "frame",
        "direction": direction,
        "payload": json.dumps(payload),
    }


class RegistryTest(unittest.TestCase):
    def test_string_entry_is_the_name(self) -> None:
        registry = AssetRegistry.from_mapping({"76": "BTCUSD_otc"})
        self.assertEqual("BTCUSD_otc", registry.name_for(76))
        self.assertEqual("76", registry.id_for("BTCUSD_otc"))

    def test_object_entry_keeps_metadata(self) -> None:
        registry = AssetRegistry.from_mapping(
            {"76": {"name": "BTCUSD_otc", "display_name": "BTC/USD OTC", "is_open": True}}
        )
        entry = registry.get(76)
        assert entry is not None
        self.assertEqual("BTC/USD OTC", entry.label)
        self.assertTrue(entry.is_open)

    def test_invalid_entry_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            AssetRegistry.from_mapping({"76": {"display_name": "no name"}})

    def test_save_and_load_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "asset_names.json"
            AssetRegistry(
                [AssetInfo(active_id="2148", name="BCHUSD-OTC", display_name="BCH OTC")]
            ).save(path)
            loaded = AssetRegistry.load(path)
        self.assertEqual(1, len(loaded))
        self.assertEqual("BCH OTC", loaded.display_name(2148))

    def test_missing_file_is_empty(self) -> None:
        self.assertEqual(0, len(AssetRegistry.load(Path("does-not-exist.json"))))


class NameMatchingTest(unittest.TestCase):
    def test_suffix_tokens_must_match(self) -> None:
        self.assertTrue(names_match("BCHUSD-OTC", "BCHUSD_otc"))
        self.assertTrue(names_match("BCHUSD_otc", "BCHUSD_OTC"))
        # A different instrument: the OTC token is missing.
        self.assertFalse(names_match("BCHUSD", "BCHUSD_otc"))
        self.assertFalse(names_match("BTCUSD-XL", "BTCUSD_otc"))

    def test_match_score(self) -> None:
        self.assertEqual(1.0, match_score("BCHUSD-OTC", "BCHUSD_otc"))
        self.assertEqual(0.0, match_score("EURUSD", "BCHUSD_otc"))


class CatalogueTest(unittest.TestCase):
    def catalogue_payload(self, frame_name: str = "underlying-list") -> dict:
        return {
            "name": frame_name,
            "msg": {
                "items": [
                    {"active_id": 2148, "name": "BCHUSD-OTC"},
                    {"active_id": 824, "name": "BCHUSD"},
                    {"active_id": 1, "name": "EURUSD-OTC"},
                    {"active_id": 2, "name": "GBPUSD-OTC"},
                    {"active_id": 3, "name": "USDJPY-OTC"},
                    {"active_id": 4, "name": "AUDCAD-OTC"},
                ]
            },
        }

    def test_finds_catalogue_in_nested_list(self) -> None:
        found = find_catalogues([frame(self.catalogue_payload())])
        self.assertEqual(1, len(found))
        self.assertEqual("msg.items", found[0].path)
        self.assertEqual(6, found[0].count)

    def test_payout_frames_are_not_catalogues(self) -> None:
        payload = {
            "name": "traders-payout",
            "msg": [{"active_id": index, "payout": 90} for index in range(1, 10)],
        }
        self.assertEqual([], find_catalogues([frame(payload)]))

    def test_small_lists_are_ignored(self) -> None:
        payload = {"name": "tiny", "msg": [{"id": 1, "name": "X"}]}
        self.assertEqual([], find_catalogues([frame(payload)]))

    def test_delta_frames_are_accepted_when_small(self) -> None:
        payload = {"name": "underlying-list-changed", "msg": {"items": [{"active_id": 9, "name": "XAUUSD"}]}}
        found = find_catalogues([frame(payload)])
        self.assertEqual(1, len(found))
        self.assertEqual("underlying-list", catalogue_family(found[0].frame_name))

    def test_outgoing_frames_are_ignored(self) -> None:
        found = find_catalogues([frame(self.catalogue_payload(), direction="out")])
        self.assertEqual([], found)

    def test_alternate_key_names(self) -> None:
        payload = {
            "name": "asset-list",
            "msg": [{"active_id": index, "symbol": f"SYM{index}"} for index in range(1, 7)],
        }
        found = find_catalogues([frame(payload)])
        self.assertEqual(1, len(found))
        self.assertEqual("symbol", found[0].name_key)


class SelectionTest(unittest.TestCase):
    def equity_list(self) -> dict:
        return {
            "name": "underlying-list",
            "msg": {
                "items": [
                    {"active_id": 1800 + index, "name": f"{index}.xhkg"}
                    for index in range(20)
                ]
            },
        }

    def bch_list(self, frame_name: str = "underlying-list") -> dict:
        return {
            "name": frame_name,
            "msg": {
                "items": [
                    {"active_id": 2148, "name": "BCHUSD-OTC"},
                    {"active_id": 824, "name": "BCHUSD"},
                    {"active_id": 1, "name": "EURUSD-OTC"},
                    {"active_id": 2, "name": "GBPUSD-OTC"},
                    {"active_id": 3, "name": "USDJPY-OTC"},
                ]
            },
        }

    def catalogues(self, *payloads: dict):
        return find_catalogues([frame(payload) for payload in payloads])

    def test_symbol_match_beats_a_larger_list(self) -> None:
        selection = select_catalogue(
            self.catalogues(self.equity_list(), self.bch_list()), "BCHUSD_otc"
        )
        self.assertTrue(selection.exact)
        self.assertEqual("2148", selection.registry.id_for("BCHUSD_otc"))

    def test_family_frames_are_merged(self) -> None:
        delta = {
            "name": "underlying-list-changed",
            "msg": {"items": [{"active_id": 99, "name": "NZDUSD-OTC"}]},
        }
        selection = select_catalogue(
            self.catalogues(self.bch_list(), delta), "BCHUSD_otc"
        )
        self.assertEqual("99", selection.registry.id_for("NZDUSD_otc"))

    def test_no_merge_keeps_a_single_frame(self) -> None:
        delta = {
            "name": "underlying-list-changed",
            "msg": {"items": [{"active_id": 99, "name": "NZDUSD-OTC"}]},
        }
        selection = select_catalogue(
            self.catalogues(self.bch_list(), delta), "BCHUSD_otc", merge=False
        )
        self.assertIsNone(selection.registry.id_for("NZDUSD_otc"))

    def test_missing_symbol_is_not_found(self) -> None:
        selection = select_catalogue(self.catalogues(self.equity_list()), "BCHUSD_otc")
        self.assertFalse(selection.found)


class ReceiverRegistryTest(unittest.TestCase):
    def test_accepts_object_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "asset_names.json"
            path.write_text(
                json.dumps({"2148": {"name": "BCHUSD-OTC"}, "1": "EURUSD-OTC"}),
                encoding="utf-8",
            )
            names = load_asset_names(path)
        self.assertEqual("BCHUSD-OTC", names["2148"])
        self.assertEqual("EURUSD-OTC", names["1"])

    def test_rejects_entry_without_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "asset_names.json"
            path.write_text(json.dumps({"2148": {"display_name": "x"}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_asset_names(path)


if __name__ == "__main__":
    unittest.main()
