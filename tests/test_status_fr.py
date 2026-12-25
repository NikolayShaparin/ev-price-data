import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from ev_price_data import status_fr


class StatusFrTest(unittest.TestCase):
    def test_status_mapping(self) -> None:
        self.assertEqual(status_fr.map_status("en_service", "libre"), "f")
        self.assertEqual(status_fr.map_status("en_service", "occupe"), "o")
        self.assertEqual(status_fr.map_status("en_service", "reserve"), "o")
        self.assertEqual(status_fr.map_status("hors_service", "libre"), "x")
        self.assertEqual(status_fr.map_status("hors_service", "inconnu"), "x")
        self.assertEqual(status_fr.map_status("inconnu", "inconnu"), "u")
        self.assertEqual(status_fr.map_status("en_service", "inconnu"), "u")

    def test_tesla_detection_uses_id_prefix_or_operator_name(self) -> None:
        self.assertTrue(status_fr.is_tesla_point("FRTSLE123", "Other"))
        self.assertTrue(status_fr.is_tesla_point("FRABC123", "Tesla"))
        self.assertTrue(status_fr.is_tesla_point("FRABC123", "Tesla France"))
        self.assertFalse(status_fr.is_tesla_point("FRABC123", "Allego"))
        self.assertFalse(status_fr.is_tesla_point("FREXAMPLE", "Tesla-Park"))

    def test_build_and_write_tiles(self) -> None:
        delivered = datetime(2026, 12, 25, 18, 30, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static_csv = root / "static.csv"
            dynamic_csv = root / "dynamic.csv"
            static_csv.write_text(
                "id_pdc_itinerance,nom_operateur,coordonneesXY\n"
                "FR*TSL*E001,Tesla,\"[2.3522, 48.8566]\"\n"
                "FR*EXA*E001,Example,\"[2.3525, 48.8567]\"\n"
                "FR*BAD*E001,Bad,not-coords\n",
                encoding="utf-8",
            )
            dynamic_csv.write_text(
                "id_pdc_itinerance,etat_pdc,occupation_pdc,horodatage\n"
                "FRTSLE001,en_service,libre,2026-12-25 18:10:00+00:00\n"
                "FR*EXA*E001,hors_service,libre,2026-12-25 17:00:00+00:00\n"
                "FR*EXA*E001,en_service,libre,2026-12-25 17:05:00+00:00\n"
                "FR*MISS*E001,en_service,libre,2026-12-25 17:05:00+00:00\n",
                encoding="utf-8",
            )

            positions = status_fr.read_static_positions(static_csv)
            self.assertEqual(len(positions), 2)
            tiles, stats = status_fr.build_tiles(dynamic_csv, positions, delivered)
            self.assertEqual(stats["points"], 2)
            self.assertEqual(stats["tesla"], 1)
            self.assertEqual(stats["duplicate"], 1)
            self.assertEqual(stats["no_position"], 1)

            out = root / "out"
            index = status_fr.write_tiles(out, tiles, delivered)
            self.assertEqual(index["schema"], 1)
            self.assertEqual(index["delivered"], "2026-12-25T18:30:00Z")
            self.assertEqual(index["points"], 2)
            self.assertEqual(len(index["tiles"]), 1)

            tile_data = json.loads((out / index["tiles"][0]).read_text(encoding="utf-8"))
            self.assertEqual(tile_data["schema"], 1)
            self.assertEqual(tile_data["delivered"], "2026-12-25T18:30:00Z")
            by_id = {p["id"]: p for p in tile_data["points"]}
            self.assertEqual(by_id["FRTSLE001"]["s"], "f")
            self.assertEqual(by_id["FRTSLE001"]["tsl"], 1)
            self.assertEqual(by_id["FRTSLE001"]["t"], "2026-12-25T18:10:00Z")
            self.assertEqual(by_id["FR*EXA*E001"]["s"], "x")
            self.assertNotIn("tsl", by_id["FR*EXA*E001"])


if __name__ == "__main__":
    unittest.main()
