import hashlib
import json
import math
import re
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ev_price_data.dataset import CHANGES, Licence, SourceInfo, tile_at, write_dataset
from ev_price_data.model import ChargingPoint
from ev_price_data.sites import build_sites

from .examples import NOW, UNITS_PER_EURO, point, tariff

FORMAT = Path(__file__).parent.parent / "docs" / "format.md"
INFO = SourceInfo("Test", "Test credit", Licence("CC0-1.0"), datetime(2026, 6, 30, tzinfo=UTC))
PRICE = tariff("0.49")


class TileAtTest(unittest.TestCase):
    def test_known_tiles(self):
        self.assertEqual((272, 177), tile_at(48.1351, 11.582, 9))
        self.assertEqual((34, 22), tile_at(48.1351, 11.582, 6))

    def test_border_belongs_to_the_tile_in_the_south_east(self):
        self.assertEqual((256, 256), tile_at(0, 0, 9))
        self.assertEqual((255, 255), tile_at(0.00001, -0.00001, 9))
        # At zoom 9, a tile is 0.703125 degrees wide.
        self.assertEqual((272, 256), tile_at(-0.00001, 16 * 0.703125, 9))
        self.assertEqual((271, 256), tile_at(-0.00001, 16 * 0.703125 - 0.00001, 9))
        border = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * 177 / 512))))
        self.assertEqual(176, tile_at(border + 0.00001, 0, 9)[1])
        self.assertEqual(177, tile_at(border - 0.00001, 0, 9)[1])

    def test_beyond_the_map(self):
        for zoom in (6, 10):
            last = 2**zoom - 1
            for latitude, y in ((90, 0), (85.06, 0), (85.05, 0), (-85.05, last), (-85.06, last), (-90, last)):
                with self.subTest(latitude=latitude, zoom=zoom):
                    self.assertEqual((0, y), tile_at(latitude, -180, zoom))
                    self.assertEqual((last, y), tile_at(latitude, 180, zoom))


class WriteDatasetTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "new" / "dataset"

    def write(self, *points: ChargingPoint, directory: Path | None = None, **options: Any) -> dict[str, bytes]:
        directory = directory or self.directory
        arguments = {"sources": {"test": INFO}, "created": NOW, **options}
        write_dataset(directory, build_sites(points, NOW, UNITS_PER_EURO), **arguments)
        return {f.relative_to(directory).as_posix(): f.read_bytes() for f in directory.rglob("*") if f.is_file()}

    def test_index(self):
        files = self.write(point(PRICE, power_kw=150), point(power_kw=150), point(PRICE, power_kw=22))
        index = json.loads(files.pop("index.json"))
        hashes = {path: hashlib.sha256(content).hexdigest()[:16] for path, content in files.items()}
        self.assertEqual({"all/10/544/355.json", "fast/6/34/22.json"}, files.keys())
        self.assertEqual(
            {
                "schema": 1,
                "created": "2026-07-01T12:00:00Z",
                "licence": "ODbL-1.0",
                "licenceUrl": "https://opendatacommons.org/licenses/odbl/1-0/",
                "sites": 1,
                "tiles": hashes,
                "sources": {
                    "test": {
                        "name": "Test",
                        "credit": "Test credit",
                        "licence": "CC0-1.0",
                        "changes": CHANGES,
                        "updated": "2026-06-30T00:00:00Z",
                        "points": 3,
                        "pricedPoints": 2,
                    }
                },
            },
            index,
        )

    def test_documented_index(self):
        blocks = re.findall(r"```json\n(.*?)```", FORMAT.read_text(encoding="utf-8"), re.DOTALL)
        all_tile, _fast_tile, documented = map(json.loads, blocks[:3])
        files = self.write(point(PRICE, sub_source="example"), sources={"test/example": INFO})
        index = json.loads(files["index.json"])
        self.assertEqual(index.keys(), documented.keys())
        [source] = documented["sources"].values()
        self.assertEqual({*index["sources"]["test/example"], "licenceUrl", "url"}, source.keys())
        self.assertEqual(CHANGES, source["changes"])
        classes = [c for site in all_tile["sites"] for c in site["classes"]]
        self.assertEqual(sum(c["points"] for c in classes), source["points"])
        self.assertEqual(sum(c["points"] for c in classes if "tariff" in c), source["pricedPoints"])

    def test_url_of_a_source(self):
        info = replace(INFO, url="https://example.org/dataset")
        index = json.loads(self.write(point(PRICE), sources={"test": info})["index.json"])
        self.assertEqual(1, index["schema"])
        self.assertEqual("https://example.org/dataset", index["sources"]["test"]["url"])

    def test_layers(self):
        files = self.write(
            point(PRICE, power_kw=150),
            point(power_kw=150, latitude=48.2),
            point(PRICE, power_kw=22, latitude=48.21),
            point(latitude=48.22),
        )
        counts = {p.split("/")[0]: len(json.loads(c)["sites"]) for p, c in files.items() if p != "index.json"}
        self.assertEqual({"all": 4, "fast": 1}, counts)

    def test_sites_on_both_sides_of_a_tile_border(self):
        # The border of `fast` tiles at longitude 11.25 is also one of `all` tiles.
        files = self.write(*(point(PRICE, power_kw=150, longitude=lon) for lon in (11.24999, 11.25)))
        self.assertEqual(
            {"all/10/543/355.json", "all/10/544/355.json", "fast/6/33/22.json", "fast/6/34/22.json", "index.json"},
            files.keys(),
        )
        for path, content in files.items():
            if path != "index.json":
                self.assertEqual(1, len(json.loads(content)["sites"]), path)

    def test_position_at_the_pole(self):
        self.assertIn("all/10/1023/0.json", self.write(point(latitude=90, longitude=180)))

    def test_same_input_gives_the_same_bytes(self):
        points = [
            point(PRICE, power_kw=150, operator="Ä"),
            point(tariff("0.59"), operator="B", latitude=48.2),
            point(source="b", operator="C", longitude=13.4),
        ]
        sources = {"test": INFO, "b": INFO}
        first = self.write(*points, sources=sources)
        second = self.write(
            *reversed(points), sources=dict(reversed(sources.items())), directory=self.directory.parent / "second"
        )
        self.assertEqual(first, second)
        sites = build_sites(points, NOW, UNITS_PER_EURO)
        third = self.directory.parent / "third"
        write_dataset(third, reversed(sites), sources, NOW)
        self.assertEqual(first, {p: (third / p).read_bytes() for p in first})

    def test_compact_utf8(self):
        content = self.write(point(operator="Ä"))["all/10/544/355.json"]
        self.assertIn('"operator":"Ä"'.encode(), content)
        self.assertNotIn(b"\n", content)

    def test_other_licence(self):
        index = json.loads(self.write(point(), licence=Licence("Own terms"))["index.json"])
        self.assertEqual("Own terms", index["licence"])
        self.assertNotIn("licenceUrl", index)

    def test_sources(self):
        index = json.loads(self.write(point(), sources={"test": INFO, "unused": INFO})["index.json"])
        self.assertEqual({"test"}, index["sources"].keys())

    def test_source_without_description(self):
        with self.assertRaisesRegex(ValueError, "other"):
            self.write(point(source="other"))
        self.assertFalse(self.directory.exists())

    def test_time_without_time_zone(self):
        with self.assertRaises(ValueError):
            self.write(point(), created=datetime(2026, 1, 1))
        with self.assertRaises(ValueError):
            SourceInfo("Test", "Test", Licence("CC0-1.0"), datetime(2026, 1, 1))

    def test_empty_directory_is_used(self):
        self.directory.mkdir(parents=True)
        self.assertIn("index.json", self.write(point()))

    def test_directory_with_content_is_refused(self):
        self.directory.mkdir(parents=True)
        for name in ("file.txt", "all"):
            entry = self.directory / name
            entry.write_text("mine") if "." in name else entry.mkdir()
            with self.subTest(name), self.assertRaises(FileExistsError):
                self.write(point())
            self.assertEqual([entry], list(self.directory.iterdir()))
            entry.unlink() if entry.is_file() else entry.rmdir()

    def test_file_as_directory_is_refused(self):
        self.directory.parent.mkdir(parents=True)
        self.directory.write_text("mine")
        with self.assertRaises(FileExistsError):
            self.write(point())
        self.assertEqual("mine", self.directory.read_text())


if __name__ == "__main__":
    unittest.main()
