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
from email.message import Message
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs
from urllib.request import Request

from ev_price_data import amenities
from ev_price_data.download import LONGEST_PAUSE_SECONDS
from ev_price_data.sources.openstreetmap import USER_AGENT

NOW = datetime(2026, 12, 27, 3, 10, tzinfo=UTC)
# Invented positions, in open sea.
LAT, LON = 40.0, -20.0
_DEGREE_M = 6_371_009 * math.pi / 180


def north(metres: float) -> float:
    """The latitude that many metres north of LAT."""
    return LAT + metres / _DEGREE_M


def node(number: int, latitude: float = LAT, longitude: float = LON, **tags: str) -> dict[str, Any]:
    tags = {key.replace("__", ":"): value for key, value in tags.items()}
    return {"type": "node", "id": number, "lat": latitude, "lon": longitude, "tags": tags}


def charger(number: int = 1, latitude: float = LAT, longitude: float = LON, **tags: str) -> dict[str, Any]:
    return node(number, latitude, longitude, **({"amenity": "charging_station", "brand": "Tesla"} | tags))


def place(number: int, metres: float, **tags: str) -> dict[str, Any]:
    return node(number, north(metres), **tags)


def answer(*elements: dict[str, Any], **other: Any) -> dict[str, Any]:
    return {"osm3s": {"timestamp_osm_base": "2026-12-27T00:00:00Z"}, "elements": list(elements)} | other


def chargers(count: int) -> list[dict[str, Any]]:
    """Chargers that are about 220 m apart."""
    return [charger(n, LAT + n * 0.002) for n in range(count)]


def failure(status: int, retry_after: int | None = None) -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return HTTPError(amenities.SERVER_URL, status, "refused", headers, io.BytesIO(b""))


class Response(io.BytesIO):
    headers: dict[str, str] = {}


class Server:
    """Stands in for `urlopen`. Gives the given answers in turn and records requests and pauses."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[Request] = []
        self.events: list[str | float] = []
        self.open = 0

    def __call__(self, request: Request, timeout: float) -> Response:
        assert self.open == 0, "a second request while one is open"
        self.requests.append(request)
        self.events.append("request")
        content = self.answers.pop(0)
        if isinstance(content, Exception):
            raise content
        server = self

        class Open(Response):
            def __enter__(self) -> "Open":
                server.open += 1
                return self

            def __exit__(self, *args: object) -> None:
                server.open -= 1

        return Open(content if isinstance(content, bytes) else json.dumps(content).encode())

    @property
    def queries(self) -> list[str]:
        return [parse_qs(r.data.decode())["data"][0] for r in self.requests]

    @property
    def pauses(self) -> list[float]:
        return [e for e in self.events if not isinstance(e, str)]


class AmenitiesTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.output = self.directory / "out" / "amenities.json"

    def previous(self, positions: int = 1, places: int = 0, **other: Any) -> Path:
        path = self.directory / "previous.json"
        sites = [{"lat": LAT, "lon": LON, "places": []} for _ in range(positions)]
        if places:
            sites[0]["places"] = [{"category": "food", "distance": 1}] * places
        path.write_text(json.dumps({"schema": 1, "sites": sites} | other), encoding="utf-8")
        return path

    def run_with(self, server: Server, previous: Path | None = None, accept_drop: bool = False) -> dict[str, Any]:
        with mock.patch("ev_price_data.download.urlopen", server):
            amenities.run(
                self.output, previous, accept_drop, sleep=server.events.append, clock=lambda: NOW
            )  # fmt: skip
        return json.loads(self.output.read_bytes())

    def places(self, *elements: dict[str, Any]) -> list[dict[str, Any]]:
        """The places of one charger with the given elements around it."""
        return amenities.places_around([amenities.Position(LAT, LON)], elements)[0]

    def categories(self, **tags: str) -> list[str]:
        return [p["category"] for p in self.places(place(1, 10, **tags))]

    def test_destination_chargers_are_left_out(self) -> None:
        elements = [
            charger(1, LAT, name="Tesla Destination Charger"),
            charger(2, north(1000), name="Destination", operator="Tesla SUPERCHARGER"),
            charger(3, north(2000)),
        ]
        found = amenities.find_positions(elements)
        self.assertEqual([p.latitude for p in found], [round(north(m), 5) for m in (1000, 2000)])

    def test_positions_closer_than_100_m_are_merged(self) -> None:
        self.assertEqual(len(amenities.find_positions([charger(1), charger(2, north(98))])), 1)
        self.assertEqual(len(amenities.find_positions([charger(1), charger(2, north(102))])), 2)

    def test_merging_does_not_chain(self) -> None:
        found = amenities.find_positions([charger(1), charger(2, north(70)), charger(3, north(140))])
        self.assertEqual([p.latitude for p in found], [LAT, round(north(140), 5)])

    def test_supercharger_is_kept_first(self) -> None:
        found = amenities.find_positions([charger(1), charger(2, north(50), name="Supercharger")])
        self.assertEqual([p.latitude for p in found], [round(north(50), 5)])

    def test_way_has_its_centre_and_unusable_elements_are_skipped(self) -> None:
        way = {"type": "way", "id": 5, "center": {"lat": LAT, "lon": LON}, "tags": {"brand": "Tesla"}}
        broken = [{"type": "way", "id": 6}, {"type": "node", "id": 7, "lat": "x", "lon": 1}]
        self.assertEqual(amenities.find_positions([way, *broken]), [amenities.Position(LAT, LON)])

    def test_positions_query(self) -> None:
        query = amenities.positions_query()
        self.assertTrue(query.startswith("[out:json][timeout:150];("))
        self.assertTrue(query.endswith(");out tags center;"))
        self.assertEqual(query.count('["amenity"="charging_station"]'), 8)
        self.assertIn('["network"~"tesla",i](27,-19,34,-13);', query)
        self.assertNotIn("area", query)

    def test_boxes_of_the_positions_query(self) -> None:
        query = amenities.positions_query()
        for key in ("brand", "operator", "network", "name"):
            for box in ("34,-25,72,45", "27,-19,34,-13"):
                self.assertIn(f'nwr["amenity"="charging_station"]["{key}"~"tesla",i]({box});', query)

    def test_places_query(self) -> None:
        around = "(around:210,40.00000,-20.00000);"
        self.assertEqual(
            amenities.places_query([amenities.Position(LAT, LON)]),
            "[out:json][timeout:150];("
            f'nwr["amenity"~"^(restaurant|fast_food|cafe|toilets|fuel)$"]{around}'
            f'nwr["shop"~"^(supermarket|bakery|convenience|kiosk)$"]{around}'
            f'nwr["toilets"="yes"]{around}'
            ");out tags center;",
        )

    def test_batches_pauses_and_user_agent(self) -> None:
        server = Server(answer(*chargers(60)), answer(), answer(), answer())
        content = self.run_with(server, self.previous())
        self.assertEqual([q.count("(around:210,") for q in server.queries], [0, 75, 75, 30])
        self.assertEqual(server.events, ["request", 15, "request", 15, "request", 15, "request"])
        for request in server.requests:
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.get_header("User-agent"), USER_AGENT)
        self.assertEqual(len(content["sites"]), 60)
        self.assertEqual(content["sites"][0]["places"], [])

    def test_busy_server_is_asked_again(self) -> None:
        server = Server(failure(429), failure(504), answer(charger()), ConnectionResetError(), b"<html>", answer())
        self.run_with(server, self.previous())
        self.assertEqual(server.pauses, [30, 60, 15, 30, 60])

    def test_answer_that_is_not_one_of_overpass_is_asked_again(self) -> None:
        server = Server({"elements": []}, {"osm3s": {}}, answer(charger()), answer())
        self.run_with(server, self.previous())
        self.assertEqual(server.pauses, [30, 60, 15])

    def test_pause_that_the_server_asks_for(self) -> None:
        server = Server(failure(429, 90), failure(503, 5), answer(charger()), answer())
        self.run_with(server, self.previous())
        self.assertEqual(server.pauses, [90, 60, 15])

    def assert_fails(self, server: Server, message: str, requests: int) -> None:
        previous = self.previous()
        self.output.parent.mkdir(exist_ok=True)
        self.output.write_bytes(b"old")
        with self.assertRaisesRegex(Exception, message):
            self.run_with(server, previous)
        self.assertEqual(len(server.requests), requests)
        self.assertEqual(self.output.read_bytes(), b"old")
        self.assertEqual(list(self.output.parent.iterdir()), [self.output])

    def test_too_long_pause_ends_the_run(self) -> None:
        self.assert_fails(Server(failure(429, LONGEST_PAUSE_SECONDS + 1)), "asked for a pause", 1)

    def test_other_client_error_ends_the_run(self) -> None:
        self.assert_fails(Server(failure(400)), "status 400", 1)

    def test_partial_answer_is_asked_again(self) -> None:
        partial = answer(charger(), remark="runtime error: Query timed out")
        server = Server(partial, answer(charger()), answer())
        self.assertEqual(len(self.run_with(server, self.previous())["sites"]), 1)
        self.assertEqual(server.pauses, [30, 15])

    def test_failed_batch_leaves_the_output_unchanged(self) -> None:
        partial = answer(remark="runtime error: out of memory")
        server = Server(answer(*chargers(30)), answer(), *[partial] * 5)
        self.assert_fails(server, "given up after 5 attempts.*out of memory", 7)
        self.assertEqual(server.pauses, [15, 15, 30, 60, 120, 240])

    def test_categories(self) -> None:
        for tags, expected in (
            ({"amenity": "restaurant"}, "food"),
            ({"amenity": "fast_food"}, "food"),
            ({"amenity": "cafe"}, "food"),
            ({"shop": "supermarket"}, "supermarket"),
            ({"shop": "bakery"}, "shop"),
            ({"shop": "convenience"}, "shop"),
            ({"shop": "kiosk"}, "shop"),
            ({"amenity": "toilets"}, "toilets"),
            ({"amenity": "fuel"}, "fuel"),
        ):
            with self.subTest(tags):
                self.assertEqual(self.categories(**tags), [expected])
        self.assertEqual(self.categories(shop="clothes"), [])
        self.assertEqual(self.categories(amenity="restaurant", toilets="yes"), ["food", "toilets"])

    def test_private_toilets_are_left_out(self) -> None:
        for access in ("private", "no"):
            self.assertEqual(self.categories(amenity="toilets", access=access), [])
            self.assertEqual(self.categories(amenity="cafe", toilets="yes", access=access), ["food"])
            self.assertEqual(self.categories(amenity="cafe", toilets="yes", toilets__access=access), ["food"])

    def test_toilets_access_counts_before_access(self) -> None:
        found = self.places(place(1, 10, amenity="cafe", toilets="yes", access="private", toilets__access="customers"))
        self.assertEqual([p.get("access") for p in found], [None, "customers"])
        found = self.places(place(1, 10, amenity="cafe", toilets="yes", access="customers", toilets__access="yes"))
        self.assertEqual([p.get("access") for p in found], ["customers", None])

    def test_limit_of_200_m(self) -> None:
        found = self.places(place(1, 199.9, amenity="fuel"), place(2, 200.1, amenity="cafe"))
        self.assertEqual(found, [{"category": "fuel", "distance": 200}])

    def test_three_nearest_of_each_category_in_order(self) -> None:
        elements = [place(n, metres, amenity="cafe", name=str(metres)) for n, metres in enumerate((90, 30, 120, 60))]
        found = self.places(place(10, 5, amenity="fuel"), *elements, place(11, 150, shop="supermarket"))
        self.assertEqual([p.get("name") for p in found], ["30", "60", "90", None, None])
        self.assertEqual([p["category"] for p in found], ["food"] * 3 + ["supermarket", "fuel"])

    def test_equal_distances_are_ordered_by_type_and_id(self) -> None:
        found = self.places(*(place(n, 20, amenity="cafe", name=str(n)) for n in (4, 2, 3, 1)))
        self.assertEqual([p["name"] for p in found], ["1", "2", "3"])

    def test_blank_fields_are_omitted_and_long_hours_kept(self) -> None:
        found = self.places(place(1, 10, amenity="cafe", name=" ", opening_hours="", access="yes"))
        self.assertEqual(found, [{"category": "food", "distance": 10}])
        hours = "; ".join(["Mo-Fr 08:00-18:00"] * 100)
        self.assertEqual(self.places(place(1, 10, amenity="cafe", opening_hours=hours))[0]["hours"], hours)

    def test_exact_file_format(self) -> None:
        cafe = place(2, 120, amenity="cafe", name="Café Example", opening_hours="Mo-Fr 08:00-18:00")
        toilets = place(3, 45, amenity="toilets", access="customers")
        server = Server(answer(charger(1, LAT + 0.000001)), answer(cafe, toilets))
        self.run_with(server, self.previous())
        expected = (
            '{"schema":1,"created":"2026-12-27T03:10:00Z","licence":"ODbL-1.0",'
            '"licenceUrl":"https://opendatacommons.org/licenses/odbl/1-0/",'
            '"attribution":"© OpenStreetMap contributors","sites":[{"lat":40.0,"lon":-20.0,"places":['
            '{"category":"food","name":"Café Example","distance":120,"hours":"Mo-Fr 08:00-18:00"},'
            '{"category":"toilets","distance":45,"access":"customers"}]}]}\n'
        )
        self.assertEqual(self.output.read_bytes(), expected.encode("utf-8"))

    def test_first_run_needs_1500_positions(self) -> None:
        with self.assertRaisesRegex(amenities.AmenitiesError, "only 1499 positions"):
            self.run_with(server := Server(answer(*chargers(1499))), accept_drop=True)
        self.assertEqual(len(server.requests), 1)
        self.assertFalse(self.output.exists())
        content = self.run_with(Server(answer(*chargers(1500)), *[answer()] * 60))
        self.assertEqual(len(content["sites"]), 1500)

    def test_drop_of_positions(self) -> None:
        server = Server(answer(*chargers(6)))
        with self.assertRaisesRegex(amenities.AmenitiesError, "only 6 positions, 10 before"):
            self.run_with(server, self.previous(10))
        self.assertEqual(len(server.requests), 1)
        self.run_with(Server(answer(*chargers(7)), answer()), self.previous(10))

    def test_drop_of_places(self) -> None:
        cafes = [place(n, 10 * n, amenity="cafe") for n in (1, 2)]
        shops = [place(n, 10 * n, shop="kiosk") for n in (3, 4, 5)]
        fuel = [place(n, 10 * n, amenity="fuel") for n in (6, 7)]
        with self.assertRaisesRegex(amenities.AmenitiesError, "only 6 places, 10 before"):
            self.run_with(Server(answer(charger()), answer(*cafes, *shops, fuel[0])), self.previous(places=10))
        self.assertFalse(self.output.exists())
        self.run_with(Server(answer(charger()), answer(*cafes, *shops, *fuel)), self.previous(places=10))

    def test_accepted_drop(self) -> None:
        content = self.run_with(Server(answer(charger()), answer()), self.previous(10, 10), accept_drop=True)
        self.assertEqual(len(content["sites"]), 1)

        with self.assertRaisesRegex(amenities.AmenitiesError, "no positions"):
            self.run_with(Server(answer()), self.previous(10), accept_drop=True)

    def test_documented_example(self) -> None:
        text = (Path(__file__).parents[1] / "docs" / "format.md").read_text(encoding="utf-8")
        documented = json.loads(re.findall(r"```json\n(.*?)```", text, re.DOTALL)[3])
        [site] = documented["sites"]
        north_of_it = site["lat"] + 120 / _DEGREE_M, site["lat"] + 45 / _DEGREE_M
        food = node(1, north_of_it[0], site["lon"], amenity="cafe", name="Example", opening_hours="Mo-Fr 08:00-18:00")
        toilets = node(2, north_of_it[1], site["lon"], amenity="toilets", access="customers")
        server = Server(answer(charger(1, site["lat"], site["lon"])), answer(food, toilets))
        self.assertEqual(self.run_with(server, self.previous(1)), documented)

    def test_unusable_previous_file(self) -> None:
        missing = self.directory / "missing.json"
        for previous in (missing, self.previous(schema=2)):
            with self.subTest(previous.name), self.assertRaisesRegex(amenities.AmenitiesError, "previous file"):
                self.run_with(server := Server(), previous)
            self.assertEqual(server.requests, [])
        with self.assertRaisesRegex(amenities.AmenitiesError, "at least 1500"):
            self.run_with(Server(answer(charger())), missing, accept_drop=True)

    def main_with(self, server: Server, *options: str, actions: str = "") -> tuple[int, str, str]:
        out, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch("ev_price_data.download.urlopen", server),
            mock.patch.dict(os.environ, {"GITHUB_ACTIONS": actions}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(errors),
        ):
            code = amenities.main(
                ["--output", str(self.output), *options], sleep=server.events.append, clock=lambda: NOW
            )  # fmt: skip
        return code, out.getvalue(), errors.getvalue()

    def test_command_line(self) -> None:
        cafe = place(2, 20, amenity="cafe")
        code, _, log = self.main_with(Server(answer(charger()), answer(cafe)), "--previous", str(self.previous()))
        self.assertEqual(code, 0)
        self.assertIn("batch 1 of 1, 1 places, ", log)
        self.assertIn("1 positions, 1 places (food 1, supermarket 0, shop 0, toilets 0, fuel 0), ", log)
        self.assertIn(f"{self.output.stat().st_size} bytes", log)
        self.assertEqual(logging.getLogger("ev_price_data").handlers, [])

    def test_command_line_accepts_a_drop(self) -> None:
        previous = ("--previous", str(self.previous(10)))
        self.assertEqual(self.main_with(Server(answer(charger())), *previous)[0], 1)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.main_with(Server(answer(charger()), answer()), *previous, "--accept-drop")[0], 0)
        self.assertTrue(self.output.exists())

    def test_command_line_failure(self) -> None:
        code, out, errors = self.main_with(Server(failure(403)), actions="true")
        self.assertEqual(code, 1)
        self.assertIn("Nothing written: ", errors)
        self.assertTrue(out.startswith("::error::Nothing written: "))
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
