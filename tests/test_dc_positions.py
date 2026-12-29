import io
import json
import math
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request

from ev_price_data import dc_positions
from ev_price_data.amenities import Position
from ev_price_data.download import DownloadError

# Also used by the app: the power classes of a site as published, and whether it has DC charging.
DC_CASES = json.loads("""
[
  {"name": "DC", "classes": [{"kw": 150, "current": "DC", "points": 2}], "dc": true},
  {"name": "slow DC", "classes": [{"kw": 24, "current": "DC", "points": 1}], "dc": true},
  {"name": "DC without power", "classes": [{"current": "DC", "points": 1}], "dc": true},
  {"name": "AC", "classes": [{"kw": 22, "current": "AC", "points": 2}], "dc": false},
  {"name": "strong AC", "classes": [{"kw": 63, "current": "AC", "points": 1}], "dc": false},
  {"name": "AC without power", "classes": [{"current": "AC", "points": 1}], "dc": false},
  {"name": "mixed", "classes": [{"kw": 22, "current": "AC", "points": 2}, {"kw": 50, "current": "DC", "points": 1}], "dc": true},
  {"name": "AC and unknown", "classes": [{"kw": 22, "current": "AC", "points": 2}, {"points": 1}], "dc": false},
  {"name": "unknown current, 22 kW", "classes": [{"kw": 22, "points": 1}], "dc": false},
  {"name": "unknown current, 49.9 kW", "classes": [{"kw": 49.9, "points": 1}], "dc": false},
  {"name": "unknown current, 50 kW", "classes": [{"kw": 50, "points": 1}], "dc": true},
  {"name": "unknown current, no power", "classes": [{"points": 1}], "dc": false}
]
""")

BASE_URL = "https://pages.invalid/data"
# Invented positions, in open sea.
LAT, LON = 40.0, -20.0
DC, AC = {"kw": 50, "current": "DC", "points": 1}, {"kw": 22, "current": "AC", "points": 1}


def north(metres: float) -> float:
    """The latitude that many metres north of LAT, as it is published."""
    return round(LAT + metres / (6_371_009 * math.pi / 180), 5)


def site(metres: float, *classes: dict[str, Any], operator: str = "Example") -> dict[str, Any]:
    return {"lat": north(metres), "lon": LON, "country": "DE", "operator": operator, "classes": list(classes or [DC])}


def tile(*sites: dict[str, Any]) -> dict[str, Any]:
    return {"schema": 1, "timeZone": "Europe/Berlin", "tariffs": [], "sites": list(sites)}


class DcRuleTest(unittest.TestCase):
    def test_sites_with_dc(self) -> None:
        for case in DC_CASES:
            with self.subTest(case["name"]):
                self.assertIs(dc_positions.has_dc({"classes": case["classes"]}), case["dc"])


class PublishedPositionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.requested: list[str] = []

    def read(self, files: dict[str, Any], base_url: str = BASE_URL) -> list[Position]:
        """The positions in a dataset with the given files, whose index lists all others."""
        index = {"schema": 1, "created": "2026-12-28T00:00:00Z"}
        index["tiles"] = {path: "0" * 16 for path in files if not path.startswith("sfoe/")}
        contents = {f"{BASE_URL}/{path}": content for path, content in ({"index.json": index} | files).items()}

        class Response(io.BytesIO):
            headers: dict[str, str] = {}

        def urlopen(request: Request, timeout: float) -> Response:
            self.requested.append(request.full_url.removeprefix(BASE_URL + "/"))
            if contents.get(request.full_url) is None:
                raise HTTPError(request.full_url, 404, "missing", {}, io.BytesIO())
            return Response(json.dumps(contents[request.full_url]).encode())

        with tempfile.TemporaryDirectory() as directory, mock.patch("ev_price_data.download.urlopen", urlopen):
            return dc_positions.published_positions(base_url, Path(directory))

    def test_sites_with_dc_from_all_tiles(self) -> None:
        files = {
            "all/10/1/2.json": tile(site(2000), site(1000, AC)),
            "all/10/1/1.json": tile(site(0, AC, DC)),
        }
        self.assertEqual(self.read(files), [Position(LAT, LON), Position(north(2000), LON)])

    def test_only_the_tiles_of_all_sites_are_read(self) -> None:
        files = {
            "all/10/1/1.json": tile(site(0)),
            "fast/6/0/0.json": tile(site(1000)),
            "sfoe/index.json": {"schema": 1, "tiles": {"all/10/2/2.json": "0" * 16}},
            "sfoe/all/10/2/2.json": tile(site(2000)),
        }
        self.assertEqual(self.read(files, BASE_URL + "/"), [Position(LAT, LON)])
        self.assertEqual(self.requested, ["index.json", "all/10/1/1.json"])

    def test_missing_tile(self) -> None:
        with self.assertRaisesRegex(DownloadError, "status 404"):
            self.read({"all/10/1/1.json": tile(site(0)), "all/10/1/2.json": None})

    def test_tile_of_another_schema(self) -> None:
        with self.assertRaisesRegex(ValueError, "all/10/1/1.json: not a file of schema 1"):
            self.read({"all/10/1/1.json": tile(site(0)) | {"schema": 2}})


class MergeTest(unittest.TestCase):
    def test_positions_closer_than_30_m_are_merged(self) -> None:
        self.assertEqual(dc_positions.dc_positions([site(0), site(28)]), [Position(LAT, LON)])
        self.assertEqual(len(dc_positions.dc_positions([site(0), site(32)])), 2)

    def test_operators_at_one_position_share_it(self) -> None:
        self.assertEqual(dc_positions.dc_positions([site(0), site(0, operator="Other")]), [Position(LAT, LON)])

    def test_result_does_not_depend_on_the_order(self) -> None:
        sites = [site(0), site(20), site(40)]
        expected = [Position(LAT, LON), Position(north(40), LON)]
        self.assertEqual(dc_positions.dc_positions(sites), expected)
        self.assertEqual(dc_positions.dc_positions(reversed(sites)), expected)

    def test_site_without_dc_does_not_take_the_place_of_another(self) -> None:
        self.assertEqual(dc_positions.dc_positions([site(0, AC), site(10)]), [Position(north(10), LON)])


class MappedStationsTest(unittest.TestCase):
    @staticmethod
    def count(total: int) -> dict[str, Any]:
        return {"type": "count", "id": 0, "tags": {"total": str(total)}}

    @staticmethod
    def station(number: int, metres: float, **tags: str) -> dict[str, Any]:
        tags = {"amenity": "charging_station"} | tags
        return {"type": "node", "id": number, "lat": LAT + metres / 111_195, "lon": LON, "tags": tags}

    def test_query(self) -> None:
        query = dc_positions.mapped_stations_query()
        self.assertEqual(query.count('nwr["amenity"="charging_station"](area);'), 2)
        for country in ("CH", "LI"):
            self.assertIn(f'area["ISO3166-1"="{country}"]', query)

    def test_stations_of_both_countries_are_merged(self) -> None:
        way = {"type": "way", "id": 1, "center": {"lat": LAT, "lon": LON}, "tags": {"amenity": "charging_station"}}
        elements = [self.station(1, 1000), self.station(2, 1020), self.count(2), way, self.count(1)]
        self.assertEqual(dc_positions.mapped_stations(elements), [Position(LAT, LON), Position(north(1000), LON)])

    def test_stations_with_only_ac_are_included(self) -> None:
        elements = [self.station(1, 0, **{"socket:type2": "2"}), self.count(1), self.station(2, 500), self.count(1)]
        self.assertEqual(len(dc_positions.mapped_stations(elements)), 2)

    def test_country_without_stations(self) -> None:
        for elements in (
            [self.count(0), self.station(1, 0), self.count(1)],
            [self.station(1, 0), self.count(1), self.count(0)],
            [self.station(1, 0), self.count(1)],
        ):
            with self.subTest(len(elements)), self.assertRaisesRegex(ValueError, "Stations in CH, LI"):
                dc_positions.mapped_stations(elements)


if __name__ == "__main__":
    unittest.main()
