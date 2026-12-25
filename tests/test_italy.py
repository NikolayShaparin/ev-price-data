import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

from ev_price_data.model import ChargingPoint, Current
from ev_price_data.sources import italy
from ev_price_data.tesla import is_operated_by_tesla

AC, DC = Current.AC, Current.DC


def node(number: int = 1, **tags: str) -> dict[str, Any]:
    return {
        "type": "node",
        "id": number,
        "lat": 45.0,
        "lon": 9.0,
        "timestamp": "2026-05-01T10:00:00Z",
        "tags": {"amenity": "charging_station"} | {key.replace("__", ":"): value for key, value in tags.items()},
    }


def count(total: int) -> dict[str, Any]:
    return {"type": "count", "id": 0, "tags": {"total": str(total)}}


def answer(*italian: dict[str, Any], san_marino: tuple[dict[str, Any], ...] = ()) -> dict[str, Any]:
    return {
        "osm3s": {"timestamp_osm_base": "2026-06-30T12:00:00Z"},
        "elements": [*san_marino, count(len(san_marino)), count(0), *italian, count(len(italian))],
    }


class ItalyTest(unittest.TestCase):
    def path(self, content: Any) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name, "answer.json")
        path.write_text(json.dumps(content), encoding="utf-8")
        return path

    def read(self, *elements: dict[str, Any], **parts: Any) -> list[ChargingPoint]:
        self.problems: Counter[str] = Counter()
        return list(italy.read_points(self.path(answer(*elements, **parts)), self.problems))

    def outlets(self, **tags: str) -> list[tuple[float | None, Current | None]]:
        return [(p.power_kw, p.current) for p in self.read(node(**tags))]

    def test_point(self) -> None:
        [point] = self.read(node(7, operator=" Esempio ", name="Piazza", socket__type2="1"))
        self.assertEqual(
            ChargingPoint(
                source="osm",
                country="IT",
                time_zone="Europe/Rome",
                latitude=45.0,
                longitude=9.0,
                point_id="node/7",
                operator="Esempio",
                site_name="Piazza",
                current=AC,
                updated=datetime(2026, 5, 1, 10, tzinfo=UTC),
            ),
            point,
        )

    def test_countries_and_centre(self) -> None:
        way = node(2) | {"type": "way", "center": {"lat": 44.0, "lon": 10.0}}
        del way["lat"], way["lon"]
        points = self.read(way, san_marino=(node(1),))
        self.assertEqual(["SM", "IT"], [p.country for p in points])
        self.assertEqual((44.0, 10.0, "way/2"), (points[1].latitude, points[1].longitude, points[1].point_id))

    def test_prices_are_ignored(self) -> None:
        [point] = self.read(node(charge="0.50 EUR/kWh", fee="yes"))
        self.assertEqual((), point.tariffs)

    def test_data_time(self) -> None:
        self.assertEqual(datetime(2026, 6, 30, 12, tzinfo=UTC), italy.data_time(self.path(answer(node()))))

    def test_element_without_timestamp(self) -> None:
        element = node()
        del element["timestamp"]
        self.assertIsNone(self.read(element)[0].updated)

    def test_failed_answers(self) -> None:
        complete = answer(node(1), node(2))
        cases = {
            "remark": complete | {"remark": "runtime error: Query timed out"},
            "no data time": complete | {"osm3s": {}},
            "element missing": complete | {"elements": complete["elements"][1:]},
            "count does not match": complete | {"elements": complete["elements"][:2] + complete["elements"][3:]},
            "last count missing": complete | {"elements": complete["elements"][:-1]},
            "nothing in Italy": answer(),
            "no elements at all": complete | {"elements": []},
        }
        for name, content in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                list(italy.read_points(self.path(content), Counter()))
            with self.subTest(name), self.assertRaises(ValueError):
                italy.data_time(self.path(content))

    def test_left_out(self) -> None:
        cases = {
            "element: not open to the public": [{"access": "private"}, {"access": "no"}, {"access": "permit"}],
            "element: disused": [{"disused": "yes"}, {"operational_status": "closed"}],
            "element: planned or under construction": [{"construction": "yes"}, {"planned": "yes"}],
            "element: not for cars": [{"motorcar": "no"}, {"motor_vehicle": "no"}, {"socket__pantograph": "1"}],
            "element: only for bicycles, scooters or devices": [
                {"bicycle": "yes"},
                {"scooter": "yes", "socket__schuko": "2"},
                {"name": "Ricarica e-Bike"},
                {"socket__bosch_3pin": "4"},
            ],
        }
        for reason, tag_sets in cases.items():
            for tags in tag_sets:
                with self.subTest(tags=tags):
                    self.assertEqual([], self.read(node(**tags)))
                    self.assertEqual({reason: 1}, self.problems)

    def test_kept(self) -> None:
        for tags in (
            {"access": "customers"},
            {"bicycle": "yes", "motorcar": "yes"},
            {"bicycle": "yes", "socket__type2": "2"},
            {"construction": "no"},
        ):
            with self.subTest(tags=tags):
                self.assertTrue(self.read(node(**tags)))

    def test_relation_of_listed_stations(self) -> None:
        relation = node(3) | {"type": "relation", "center": {"lat": 45.0, "lon": 9.0}}
        relation["members"] = [{"type": "node", "ref": 1}]
        self.assertEqual(["node/1"], [p.point_id for p in self.read(node(1), relation)])

    def test_tesla(self) -> None:
        for tags in (
            {"brand": "Tesla"},
            {"network": "Tesla Supercharger"},
            {"operator": "Albergo", "brand": "Tesla, Inc."},
            {"socket__tesla_supercharger": "4"},
            {"operator": "Albergo", "ref__EU__EVSE": "IT*TSL*E1", "capacity": "2"},
        ):
            with self.subTest(tags=tags):
                points = self.read(node(**tags))
                self.assertTrue(all(is_operated_by_tesla(p) for p in points))

    def test_tesla_in_the_name_only(self) -> None:
        [point] = self.read(node(operator="Esempio", name="Tesla Supercharger"))
        self.assertFalse(is_operated_by_tesla(point))

    def test_operator_order(self) -> None:
        cases = [
            ({"operator": "A", "network": "B", "brand": "C"}, "A"),
            ({"network": "B", "brand": "C"}, "B"),
            ({"brand": "C"}, "C"),
            ({}, None),
        ]
        for tags, expected in cases:
            with self.subTest(tags=tags):
                self.assertEqual(expected, self.read(node(**tags))[0].operator)

    def test_power_formats(self) -> None:
        cases = {
            "22 kW": 22, "22kW": 22, "22000": 22, "22": 22, "3,7 kW": 3.7, "22 kVA": 22, "7400 W": 7.4,
            "22;22": 22, "11;22": None, "2x22kW": None, "11-22 kW": None, "150 kW": None, "700": None, "": None,
        }  # fmt: skip
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual([(expected, AC)], self.outlets(socket__type2="1", socket__type2__output=text))

    def test_one_value_for_each_socket(self) -> None:
        self.assertEqual([(22, AC), (11, AC)], self.outlets(socket__type2="2", socket__type2__output="22 kW;11 kW"))

    def test_alternative_and_separate_sockets(self) -> None:
        tags = {
            "socket__type2_combo": "1",
            "socket__type2_combo__output": "50 kW",
            "socket__chademo": "1",
            "socket__chademo__output": "50 kW",
            "socket__type2": "1",
            "socket__type2__output": "22 kW",
        }
        self.assertEqual([(50, DC), (22, AC)], self.outlets(**tags))
        self.assertEqual([(50, DC)], self.outlets(**tags, capacity="1"))
        self.assertEqual([(50, DC), (22, AC), (22, AC), (22, AC)], self.outlets(**tags, capacity="4"))

    def test_socket_of_unknown_power_adds_no_point(self) -> None:
        tags = {"socket__type2_combo": "1", "socket__type2_combo__output": "50 kW", "socket__chademo": "1"}
        self.assertEqual([(50, DC)], self.outlets(**tags))

    def test_implausible_numbers(self) -> None:
        cases: list[tuple[dict[str, str], int]] = [
            ({"capacity": "350"}, 1),
            ({"capacity": "22"}, 1),
            ({"capacity": "22.8"}, 1),
            ({"capacity": "8"}, 8),
            ({"capacity": "12", "socket__type2": "2"}, 2),
            ({"capacity": "4", "socket__type2": "yes"}, 4),
            ({"socket__type2": "22"}, 1),
            ({"socket__type2": "300"}, 1),
            ({"socket__type2": "no", "capacity": "2"}, 2),
        ]
        for tags, expected in cases:
            with self.subTest(tags=tags):
                self.assertEqual(expected, len(self.outlets(**tags)))

    def test_evse_ids(self) -> None:
        points = self.read(node(capacity="3", ref__EU__EVSE="IT*AAA*E1; IT*AAA*E2"))
        self.assertEqual(["IT*AAA*E1", "IT*AAA*E2", None], [p.evse_id for p in points])
        self.assertEqual(2, len(self.read(node(ref__EU__EVSE="IT*AAA*E1, IT*AAA*E2"))))
        self.assertIsNone(self.read(node(ref__EU__EVSE="???"))[0].evse_id)

    def test_download(self) -> None:
        with mock.patch.object(italy, "download") as download:
            target = italy.download_file(Path("raw"))
        [call] = download.call_args_list
        self.assertEqual(("https://overpass.private.coffee/api/interpreter", target), call.args)
        self.assertEqual([italy.QUERY], parse_qs(call.kwargs["data"].decode("ascii"))["data"])
        self.assertEqual(
            "ev-price-data/1.0 (+https://github.com/NikolayShaparin/ev-price-data)", call.kwargs["user_agent"]
        )
        self.assertEqual(2, call.kwargs["attempts"])


if __name__ == "__main__":
    unittest.main()
