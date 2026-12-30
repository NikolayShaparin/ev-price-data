import contextlib
import io
import json
import logging
import math
import os
import re
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.request import Request

from ev_price_data import amenities, dc_amenities
from ev_price_data.dataset import content_hash
from ev_price_data.sources.openstreetmap import USER_AGENT

FORMAT = Path(__file__).parents[1] / "docs" / "format.md"
NOW = datetime(2026, 12, 28, 3, 10, tzinfo=UTC)
DATASET = "https://pages.invalid/data"
# Invented positions, in open sea.
LAT, LON = 40.0, -20.0
STATION_LAT = 41.0
_DEGREE_M = 6_371_009 * math.pi / 180


def node(number: int, latitude: float, longitude: float = LON, **tags: str) -> dict[str, Any]:
    return {"type": "node", "id": number, "lat": latitude, "lon": longitude, "tags": tags}


def cafe(number: int, latitude: float = LAT, longitude: float = LON) -> dict[str, Any]:
    return node(number, latitude + 0.0001, longitude, amenity="cafe")


def answer(*elements: dict[str, Any], **other: Any) -> dict[str, Any]:
    return {"osm3s": {"timestamp_osm_base": "2026-12-28T00:00:00Z"}, "elements": list(elements)} | other


def count(total: int) -> dict[str, Any]:
    return {"type": "count", "id": 0, "tags": {"total": str(total)}}


def stations(number: int) -> dict[str, Any]:
    """The answer with that many stations about 55 m apart, the last one in Liechtenstein."""
    nodes = [node(n, STATION_LAT + n * 0.0005) for n in range(number)]
    return answer(*nodes[:-1], count(number - 1), nodes[-1], count(1))


def failure(status: int) -> HTTPError:
    return HTTPError(amenities.SERVER_URL, status, "refused", {}, io.BytesIO())


class Response(io.BytesIO):
    headers: dict[str, str] = {}


class Web:
    """Stands in for `urlopen`: a published dataset with sites about 55 m apart, and the OpenStreetMap server."""

    def __init__(self, sites: int, *answers: Any, positions: list[tuple[float, float]] | None = None) -> None:
        positions = positions or [(LAT + n * 0.0005, LON) for n in range(sites)]
        classes = [{"kw": 150, "current": "DC", "points": 1}]
        tile = {"schema": 1, "sites": [{"lat": a, "lon": o, "classes": classes} for a, o in positions]}
        index = {"schema": 1, "created": "2026-12-28T00:00:00Z", "tiles": {"all/10/1/1.json": "0" * 16}}
        self.files = {f"{DATASET}/index.json": index, f"{DATASET}/all/10/1/1.json": tile}
        self.answers = list(answers)
        self.requests: list[Request] = []
        self.pauses: list[float] = []

    def __call__(self, request: Request, timeout: float) -> Response:
        if request.full_url != amenities.SERVER_URL:
            return Response(json.dumps(self.files[request.full_url]).encode())
        self.requests.append(request)
        content = self.answers.pop(0)
        if isinstance(content, Exception):
            raise content
        return Response(json.dumps(content).encode())

    @property
    def batches(self) -> list[int]:
        """The number of positions in each request for places."""
        queries = [parse_qs(r.data.decode())["data"][0] for r in self.requests]
        return [q.count("(around:") // 3 for q in queries if "(around:" in q]


class DcAmenitiesTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.output = self.directory / "out" / "amenities"

    def previous(self, sites: int = 1, places: int = 0, stations: int = 2, **other: Any) -> Path:
        directory = self.directory / "previous"
        directory.mkdir(exist_ok=True)
        index = {"schema": 1, "created": "2026-12-21T03:10:00Z", **amenities.LICENCE_FIELDS}
        index |= {"sites": sites, "places": places, "mappedStations": stations, "tiles": {"10/1/1.json": "0" * 16}}
        (directory / "index.json").write_text(json.dumps(index | other), encoding="utf-8")
        return directory

    def run_with(self, web: Web, previous: Path | None = None, accept_drop: bool = False) -> dict[str, Any]:
        """The index of the files written."""
        with mock.patch("ev_price_data.download.urlopen", web):
            dc_amenities.run(DATASET, self.output, previous, accept_drop, sleep=web.pauses.append, clock=lambda: NOW)
        dc_amenities.check(self.output)
        return json.loads((self.output / "index.json").read_bytes())

    def assert_fails(self, web: Web, message: str, previous: Path | None, **options: Any) -> None:
        with self.assertRaisesRegex(Exception, message):
            self.run_with(web, previous, **options)
        self.assertFalse(self.output.exists())
        self.assertEqual(web.answers, [])

    def test_batches_of_100_with_pauses(self) -> None:
        web = Web(203, stations(2), answer(cafe(1)), answer(), answer(cafe(2, STATION_LAT)))
        index = self.run_with(web, self.previous())
        self.assertEqual(web.batches, [100, 100, 5])
        self.assertEqual(web.pauses, [15, 15, 15])
        self.assertEqual((index["sites"], index["places"], index["mappedStations"]), (205, 6, 2))

    def test_user_agent(self) -> None:
        web = Web(1, stations(2), answer())
        self.run_with(web, self.previous())
        self.assertEqual({r.get_header("User-agent") for r in web.requests}, {USER_AGENT})

    def test_busy_server_and_partial_answer_are_asked_again(self) -> None:
        partial = answer(cafe(1), remark="runtime error: Query timed out")
        web = Web(1, failure(429), stations(2), failure(504), partial, answer(cafe(1), cafe(2)))
        self.assertEqual(self.run_with(web, self.previous())["places"], 2)
        self.assertEqual(web.pauses, [30, 15, 30, 60])

    def test_failed_batch_writes_nothing(self) -> None:
        partial = answer(remark="runtime error: out of memory")
        self.assert_fails(Web(150, stations(2), answer(), *[partial] * 5), "given up after 5", self.previous())
        self.assertEqual([p.name for p in self.directory.iterdir()], ["previous"])

    def test_first_run_needs_enough_positions(self) -> None:
        with (
            mock.patch.object(dc_amenities, "_MINIMUM_POSITIONS", 10),
            mock.patch.object(dc_amenities, "_MINIMUM_STATIONS", 4),
            mock.patch.object(dc_amenities, "_MINIMUM_PLACES", 3),
        ):
            self.assert_fails(Web(5, stations(4)), "only 9 positions, at least 10", None, accept_drop=True)
            self.assert_fails(Web(9, stations(3)), "only 3 stations in Switz.*at least 4", None, accept_drop=True)
            places = [cafe(1), node(2, LAT, amenity="fuel"), node(3, LAT, shop="kiosk")]
            empty = Web(6, stations(4), answer())
            self.assert_fails(empty, "only 0 places, at least 3", None, accept_drop=True)
            near_one = [node(n, LAT - 0.0015, amenity=a) for n, a in ((1, "cafe"), (2, "fuel"))]
            self.assert_fails(Web(6, stations(4), answer(*near_one)), "only 2 places, at least 3", None)
            self.assertEqual(self.run_with(Web(6, stations(4), answer(*places)))["sites"], 10)

    def test_minimums_of_a_first_run(self) -> None:
        self.assertEqual((dc_amenities._MINIMUM_POSITIONS, dc_amenities._MINIMUM_STATIONS), (25_000, 2_300))
        self.assertEqual(dc_amenities._MINIMUM_PLACES, 85_000)

    def test_drop_of_positions(self) -> None:
        self.assert_fails(Web(4, stations(2)), "only 6 positions, 10 before", self.previous(10))
        self.run_with(Web(5, stations(2), answer()), self.previous(10))

    def test_drop_of_stations_in_switzerland_and_liechtenstein(self) -> None:
        previous = self.previous(100, stations=10)
        self.assert_fails(Web(94, stations(6)), "only 6 stations in Switzerland and Liechtenstein, 10 before", previous)
        self.run_with(Web(93, stations(7), answer()), previous)

    def test_drop_of_places(self) -> None:
        places = [cafe(1), node(2, LAT, amenity="fuel")]
        self.assert_fails(Web(1, stations(2), answer(*places)), "only 2 places, 3 before", self.previous(places=3))
        self.run_with(Web(1, stations(2), answer(*places)), self.previous(places=2))

    def test_accepted_drop(self) -> None:
        index = self.run_with(Web(1, stations(2), answer()), self.previous(100, 100, 100), accept_drop=True)
        self.assertEqual((index["sites"], index["places"], index["mappedStations"]), (3, 0, 2))

    def test_dataset_without_dc_is_never_accepted(self) -> None:
        web = Web(1)
        for site in web.files[f"{DATASET}/all/10/1/1.json"]["sites"]:
            site["classes"] = [{"kw": 22, "current": "AC", "points": 1}]
        self.assert_fails(web, "no site with DC", self.previous(100), accept_drop=True)
        self.assertEqual(web.requests, [])

    def test_no_station_is_never_accepted(self) -> None:
        self.assert_fails(Web(1, answer(count(0), count(0))), "Stations in CH, LI", self.previous(), accept_drop=True)

    def test_unusable_previous_files(self) -> None:
        for previous in (self.directory / "missing", self.previous(schema=2)):
            with self.subTest(previous.name):
                self.assert_fails(web := Web(1), "cannot be used", previous)
                self.assertEqual(web.requests, [])
        self.assert_fails(Web(1, stations(2)), "at least 2300", self.previous(schema=2), accept_drop=True)

    def test_existing_output_is_kept(self) -> None:
        self.output.mkdir(parents=True)
        with self.assertRaisesRegex(amenities.AmenitiesError, "exists already"):
            self.run_with(web := Web(1), self.previous())
        self.assertEqual(web.requests, [])

    def test_station_near_a_published_position_shares_it(self) -> None:
        web = Web(0, stations(2), answer(), positions=[(STATION_LAT + 0.0001, LON)])
        index = self.run_with(web, self.previous())
        self.assertEqual((index["sites"], index["mappedStations"]), (2, 2))

    def test_documented_files(self) -> None:
        blocks = re.findall(r"```json\n(.*?)```", FORMAT.read_text(encoding="utf-8"), re.DOTALL)
        index, tile = map(json.loads, blocks[4:6])
        first, second = tile["sites"]
        food = node(1, first["lat"] + 120 / _DEGREE_M, first["lon"], amenity="cafe", name="Example")
        food["tags"]["opening_hours"] = "Mo-Fr 08:00-18:00"
        toilets = node(2, first["lat"] + 45 / _DEGREE_M, first["lon"], amenity="toilets", access="customers")
        web = Web(0, answer(), answer(food, toilets), positions=[(s["lat"], s["lon"]) for s in (first, second)])
        with mock.patch.object(dc_amenities, "mapped_stations", return_value=[]):
            written = self.run_with(web, self.previous(stations=0))
        self.assertEqual(written, index)
        self.assertEqual(json.loads((self.output / "10/544/355.json").read_bytes()), tile)

    def test_sites_are_in_the_file_of_their_map_area(self) -> None:
        web = Web(0, stations(2), answer(cafe(1, 48.2, 12.0)), positions=[(48.1351, 11.582), (48.2, 12.0)])
        index = self.run_with(web, self.previous())
        self.assertEqual(len(index["tiles"]), 3)
        files = {p.relative_to(self.output).as_posix() for p in self.output.rglob("*.json")}
        self.assertEqual(files, {"index.json", *index["tiles"]})
        [site] = json.loads((self.output / "10/546/355.json").read_bytes())["sites"]
        self.assertEqual(site, {"lat": 48.2, "lon": 12.0, "places": [{"category": "food", "distance": 11}]})

    def test_check(self) -> None:
        self.run_with(Web(1, stations(2), answer()), self.previous())
        index_file = self.output / "index.json"
        index = json.loads(index_file.read_bytes())
        path = min(index["tiles"])
        content = (self.output / path).read_bytes()

        (self.output / path).write_bytes(content + b" ")
        with self.assertRaisesRegex(amenities.AmenitiesError, "does not have the hash"):
            dc_amenities.check(self.output)
        (self.output / path).unlink()
        with self.assertRaisesRegex(amenities.AmenitiesError, "cannot be read"):
            dc_amenities.check(self.output)
        (self.output / path).write_bytes(content)
        dc_amenities.check(self.output)

        (self.directory / "outside.json").write_bytes(content)
        for change in (
            {"schema": 2},
            {"tiles": {}},
            {"tiles": {"../../outside.json": content_hash(content)}},
            {"sites": "3"},
            {"attribution": None},
        ):
            with self.subTest(change), self.assertRaises(amenities.AmenitiesError):
                index_file.write_text(json.dumps(index | change), encoding="utf-8")
                dc_amenities.check(self.output)
        index_file.write_bytes(b"[")
        with self.assertRaisesRegex(amenities.AmenitiesError, "index.json cannot be used"):
            dc_amenities.check(self.output)

    def main_with(self, web: Web, *arguments: str) -> tuple[int, str, str]:
        out, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ev_price_data.download.urlopen", web),
            mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(errors),
        ):
            code = dc_amenities.main(arguments, sleep=web.pauses.append, clock=lambda: NOW)
        return code, out.getvalue(), errors.getvalue()

    def test_command_line(self) -> None:
        collect = ("collect", "--dataset-url", DATASET, "--output", str(self.output))
        options = ("--previous", str(self.previous(100)))
        code, out, _ = self.main_with(Web(1, stations(2)), *collect, *options)
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("::error::Nothing written: only 3 positions, 100 before"))

        web = Web(1, stations(2), answer(cafe(1)))
        code, _, log = self.main_with(web, *collect, *options, "--accept-drop", "--user-agent", "client/1.0")
        self.assertEqual(code, 0)
        self.assertEqual({r.get_header("User-agent") for r in web.requests}, {"client/1.0"})
        self.assertIn("1 tiles of 2026-12-28T00:00:00Z with 1 sites read, 1 positions with DC, ", log)
        self.assertNotIn("pages.invalid", log)
        self.assertIn("3 positions, 1 places (food 1, supermarket 0, shop 0, toilets 0, fuel 0), 3 files, ", log)
        self.assertEqual(logging.getLogger("ev_price_data").handlers, [])

        self.assertEqual(self.main_with(Web(1), "check", str(self.output)), (0, "", ""))
        (self.output / "index.json").unlink()
        code, out, errors = self.main_with(Web(1), "check", str(self.output))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("index.json cannot be used", errors)


if __name__ == "__main__":
    unittest.main()
