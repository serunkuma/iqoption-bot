"""Tests for the asset registry and catalogue extraction."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from components.receiver import load_asset_names
from engines.market.assets import AssetInfo, AssetRegistry
from tools.history_data.catalogue import (
    best_catalogue,
    find_catalogues,
    pin_active_id,
    registry_from,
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

    def test_name_lookup_is_case_insensitive(self) -> None:
        registry = AssetRegistry.from_mapping({"76": "BTCUSD_otc"})
        self.assertEqual("76", registry.id_for("btcusd_otc"))

    def test_invalid_entry_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            AssetRegistry.from_mapping({"76": {"display_name": "no name"}})
        with self.assertRaises(ValueError):
            AssetRegistry.from_mapping({"76": 5})  # type: ignore[dict-item]

    def test_matches(self) -> None:
        registry = AssetRegistry.from_mapping({"76": "BTCUSD_otc"})
        self.assertTrue(registry.matches(76, "BTCUSD_otc"))
        self.assertFalse(registry.matches(76, "EURUSD_otc"))
        self.assertFalse(registry.matches(99, "BTCUSD_otc"))

    def test_save_and_load_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "asset_names.json"
            registry = AssetRegistry(
                [AssetInfo(active_id="76", name="BTCUSD_otc", display_name="BTC/USD OTC")]
            )
            registry.save(path)
            loaded = AssetRegistry.load(path)
        self.assertEqual(1, len(loaded))
        self.assertEqual("BTC/USD OTC", loaded.display_name(76))

    def test_missing_file_is_empty(self) -> None:
        self.assertEqual(0, len(AssetRegistry.load(Path("does-not-exist.json"))))

    def test_empty_registry_is_falsey(self) -> None:
        self.assertFalse(AssetRegistry.empty())
        self.assertTrue(AssetRegistry.from_mapping({"1": "X"}))


class CatalogueTest(unittest.TestCase):
    def catalogue_payload(self, frame_name: str = "instruments") -> dict:
        return {
            "name": frame_name,
            "msg": [
                {"id": 76, "name": "BTCUSD_otc", "display_name": "BTC/USD OTC", "is_open": True},
                {"id": 1, "name": "EURUSD_otc", "display_name": "EUR/USD OTC", "is_open": True},
                {"id": 2, "name": "GBPUSD", "display_name": "GBP/USD", "is_open": False},
                {"id": 3, "name": "USDJPY", "display_name": "USD/JPY", "is_open": True},
                {"id": 4, "name": "AUDCAD", "display_name": "AUD/CAD", "is_open": True},
                {"id": 5, "name": "NZDUSD", "display_name": "NZD/USD", "is_open": True},
            ],
        }

    def test_finds_catalogue_in_msg_list(self) -> None:
        found = find_catalogues([frame(self.catalogue_payload())])
        self.assertEqual(1, len(found))
        self.assertEqual("instruments", found[0].frame_name)
        self.assertEqual(6, found[0].count)
        self.assertEqual("id", found[0].id_key)
        self.assertEqual("name", found[0].name_key)

    def test_payout_frames_are_not_catalogues(self) -> None:
        payload = {
            "name": "traders-payout",
            "msg": [
                {"active_id": index, "payout": 90} for index in range(1, 10)
            ],
        }
        self.assertEqual([], find_catalogues([frame(payload)]))

    def test_small_lists_are_ignored(self) -> None:
        payload = {"name": "tiny", "msg": [{"id": 1, "name": "X"}]}
        self.assertEqual([], find_catalogues([frame(payload)]))

    def test_nested_list_under_msg_is_found(self) -> None:
        payload = {
            "name": "init",
            "msg": {"instruments": self.catalogue_payload()["msg"]},
        }
        found = find_catalogues([frame(payload)])
        self.assertEqual(1, len(found))
        self.assertEqual("msg.instruments", found[0].path)

    def test_outgoing_frames_are_ignored(self) -> None:
        found = find_catalogues([frame(self.catalogue_payload(), direction="out")])
        self.assertEqual([], found)

    def test_best_catalogue_is_the_largest(self) -> None:
        small = {
            "name": "small",
            "msg": [{"id": index, "name": f"ASSET{index}"} for index in range(5)],
        }
        found = find_catalogues([frame(small), frame(self.catalogue_payload())])
        best = best_catalogue(found)
        assert best is not None
        self.assertEqual("instruments", best.frame_name)

    def test_registry_from_catalogue(self) -> None:
        found = find_catalogues([frame(self.catalogue_payload())])
        registry = registry_from(found[0])
        self.assertEqual("76", registry.id_for("BTCUSD_otc"))
        self.assertEqual("BTC/USD OTC", registry.display_name(76))

    def test_alternate_key_names(self) -> None:
        payload = {
            "name": "asset-list",
            "msg": [
                {"active_id": index, "symbol": f"SYM{index}"} for index in range(1, 7)
            ],
        }
        found = find_catalogues([frame(payload)])
        self.assertEqual(1, len(found))
        self.assertEqual("active_id", found[0].id_key)
        self.assertEqual("symbol", found[0].name_key)

    def test_pin_active_id_writes_settings(self) -> None:
        found = find_catalogues([frame(self.catalogue_payload())])
        registry = registry_from(found[0])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"asset": {"active_id": None}}), encoding="utf-8")
            resolved = pin_active_id(path, registry, "BTCUSD_otc")
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual("76", resolved)
        self.assertEqual(76, payload["asset"]["active_id"])

    def test_pin_unknown_symbol_does_nothing(self) -> None:
        registry = AssetRegistry.from_mapping({"76": "BTCUSD_otc"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({"asset": {"active_id": None}}), encoding="utf-8")
            self.assertIsNone(pin_active_id(path, registry, "NOPE"))
            payload = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsNone(payload["asset"]["active_id"])


class ReceiverRegistryTest(unittest.TestCase):
    def test_accepts_object_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "asset_names.json"
            path.write_text(
                json.dumps({"76": {"name": "BTCUSD_otc"}, "1": "EURUSD_otc"}),
                encoding="utf-8",
            )
            names = load_asset_names(path)
        self.assertEqual("BTCUSD_otc", names["76"])
        self.assertEqual("EURUSD_otc", names["1"])

    def test_rejects_entry_without_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "asset_names.json"
            path.write_text(json.dumps({"76": {"display_name": "x"}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_asset_names(path)


if __name__ == "__main__":
    unittest.main()
