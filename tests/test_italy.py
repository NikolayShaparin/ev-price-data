import json
import re
import tempfile
import threading
import unittest
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import parse_qs

from ev_price_data.download import LONGEST_PAUSE_SECONDS, DownloadError
from ev_price_data.model import ChargingPoint, Current
from ev_price_data.sources import italy, openstreetmap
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


def answer(*countries: tuple[dict[str, Any], ...], moment: str = "2026-06-30T12:00:00Z") -> dict[str, Any]:
    """The answer for one part, with the elements of each of its countries."""
    return {
        "osm3s": {"timestamp_osm_base": moment},
        "elements": [entry for elements in countries for entry in (*elements, count(len(elements)))],
    }


STRIPS = len(italy.QUERIES) - 1


def parts(
    *italian: dict[str, Any], san_marino: tuple[dict[str, Any], ...] = (), strips: dict[int, Any] | None = None
) -> list[Any]:
    """The answers for all parts. `italian` are in the first strip, `strips` replaces whole answers."""
    others = [answer((node(1000 + n),)) for n in range(STRIPS)]
    others[0] = answer(italian or (node(1000),))
    for number, content in (strips or {}).items():
        others[number] = content
    return [answer(san_marino, ()), *others]


class ItalyTest(unittest.TestCase):
    def paths(self, contents: list[Any]) -> list[Path]:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        paths = [Path(directory.name, f"{number}.json") for number in range(len(contents))]
        for path, content in zip(paths, contents):
            path.write_text(json.dumps(content), encoding="utf-8")
        return paths

    def read(self, *elements: dict[str, Any], **other: Any) -> list[ChargingPoint]:
        """The points of the given elements, without those that fill the other strips."""
        self.problems: Counter[str] = Counter()
        points = italy.read_points(self.paths(parts(*elements, **other)), self.problems)
        fillers = {f"node/{1000 + n}" for n in range(STRIPS)}
        return [p for p in points if p.point_id not in fillers]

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

    def test_element_of_two_strips_is_used_once(self) -> None:
        points = self.read(node(1), node(2), san_marino=(node(2),), strips={5: answer((node(1), node(3)))})
        expected = [("SM", "node/2"), ("IT", "node/1"), ("IT", "node/3")]
        self.assertEqual(expected, [(p.country, p.point_id) for p in points])

    def test_prices_are_ignored(self) -> None:
        [point] = self.read(node(charge="0.50 EUR/kWh", fee="yes"))
        self.assertEqual((), point.tariffs)

    def test_data_time_is_that_of_the_oldest_part(self) -> None:
        older = answer((node(1),), moment="2026-06-30T11:00:00Z")
        paths = self.paths(parts(strips={3: older}))
        self.assertEqual(datetime(2026, 6, 30, 11, tzinfo=UTC), italy.data_time(paths))

    def test_element_without_timestamp(self) -> None:
        element = node()
        del element["timestamp"]
        self.assertIsNone(self.read(element)[0].updated)

    def test_failed_answers(self) -> None:
        complete = answer((node(1), node(2)))
        cases = {
            "not an object": [],
            "remark": complete | {"remark": "runtime error: Query timed out"},
            "no data time": complete | {"osm3s": {}},
            "element missing": complete | {"elements": complete["elements"][1:]},
            "count missing": complete | {"elements": complete["elements"][:-1]},
            "unreadable element": complete | {"elements": ["x", count(1)]},
            "nothing in the strip": answer(()),
            "no elements at all": complete | {"elements": []},
        }
        for name, content in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                list(italy.read_points(self.paths(parts(strips={2: content})), Counter()))
            with self.subTest(name), self.assertRaises(ValueError):
                italy.data_time(self.paths(parts(strips={2: content})))

    def test_incomplete_set_of_parts(self) -> None:
        paths = self.paths(parts())[:-1]
        with self.assertRaises(ValueError):
            list(italy.read_points(paths, Counter()))
        with self.assertRaises(ValueError):
            italy.data_time(paths)

    def test_strips_cover_italy(self) -> None:
        boxes = [
            [float(edge) for edge in re.search(r"\(([\d.]+),([\d.]+),([\d.]+),([\d.]+)\)", query).groups()]
            for query in italy.QUERIES[1:]
        ]
        self.assertEqual(8, len(boxes))
        self.assertLessEqual(boxes[0][0], 35.3)
        self.assertGreaterEqual(boxes[-1][2], 47.2)
        for number, (south, west, north, east) in enumerate(boxes):
            self.assertLess(south, north)
            self.assertLessEqual(west, 6.6)
            self.assertGreaterEqual(east, 18.6)
            if number:
                self.assertEqual(boxes[number - 1][2], south)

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
        # Also if the members are in another part.
        points = self.read(relation, strips={4: answer((node(1),))})
        self.assertEqual(["node/1"], [p.point_id for p in points])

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



def refused(status: int = 504, *, pause: float | None = 10, body: str = "The server is probably Too Busy") -> DownloadError:
    return DownloadError("refused", status, body, pause)


def failed(status: int | None = 502) -> DownloadError:
    return DownloadError("failed", status)


class OthersDone:
    """Stands in for the event: set during the wait with the given number, from 1."""

    def __init__(self, set_at: int | None = None) -> None:
        self.set_at = set_at
        self.waits: list[float] = []
        self.passed: Any = None
        """Told how long each wait is, to move a clock."""

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        if self.passed is not None:
            self.passed(seconds)
        return self.is_set()

    def is_set(self) -> bool:
        return self.set_at is not None and len(self.waits) >= self.set_at


class DownloadTest(unittest.TestCase):
    def ask(
        self,
        *answers: Any,
        others_done: Any = None,
        lasting: float = 0,
    ) -> str:
        """The answers to the requests in their order: an error, the content of an answer, or None for a
        complete part. Returns "done" or the message of the error.
        """
        self.pauses: list[float] = []
        self.asked: list[int] = []
        self.now = 0.0
        remaining = list(answers)

        def download(url: str, target: Path, *, data: bytes, **_: Any) -> None:
            [query] = parse_qs(data.decode("ascii"))["data"]
            number = italy.QUERIES.index(query)
            self.asked.append(number + 1)
            self.now += lasting
            content = remaining.pop(0)
            if isinstance(content, DownloadError):
                raise content
            if content is None:
                content = parts()[number]
            target.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")

        def sleep(seconds: float) -> None:
            self.pauses.append(seconds)
            self.now += seconds

        def passed(seconds: float) -> None:
            self.now += seconds

        if isinstance(others_done, OthersDone):
            others_done.passed = passed
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with mock.patch.object(openstreetmap, "download", side_effect=download):
            try:
                self.paths = italy.download_files(
                    Path(directory.name), others_done, sleep=sleep, clock=lambda: self.now
                )
                result = "done"
            except DownloadError as error:
                result = str(error)
        self.assertEqual([], remaining)
        return result

    def test_parts_one_after_another(self) -> None:
        with self.assertLogs("ev_price_data.osm", "INFO") as logs:
            self.assertEqual("done", self.ask(*[None] * 9))
        self.assertEqual(list(range(1, 10)), self.asked)
        self.assertEqual([2] * 8, self.pauses)
        self.assertEqual(9, len(set(self.paths)))
        self.assertEqual(9, len(list(italy.read_points(self.paths, Counter()))) + 1)
        self.assertEqual(
            "overpass.private.coffee/api/interpreter: part 2 of 9 arrived, 1 elements, 0.0 s, 2 of 9 parts read",
            logs.records[1].getMessage(),
        )

    def test_request(self) -> None:
        with mock.patch.object(openstreetmap, "download", side_effect=failed(400)) as download, self.assertRaises(DownloadError):
            italy.download_files(Path("raw"))
        [call] = download.call_args_list
        self.assertEqual("https://overpass.private.coffee/api/interpreter", call.args[0])
        self.assertEqual([italy.QUERIES[0]], parse_qs(call.kwargs["data"].decode("ascii"))["data"])
        self.assertEqual(
            "ev-price-data/1.0 (+https://github.com/NikolayShaparin/ev-price-data)", call.kwargs["user_agent"]
        )
        self.assertEqual(1, call.kwargs["attempts"])

    def test_the_error_states_the_requested_pause_of_the_last_answer(self) -> None:
        for answers, expected in (((failed(400),), None), ((refused(429, pause=400),), 400)):
            with (
                self.subTest(expected=expected),
                mock.patch.object(openstreetmap, "download", side_effect=answers),
                self.assertRaises(DownloadError) as raised,
            ):
                italy.download_files(Path("raw"))
            self.assertEqual(expected, raised.exception.requested_pause)

    def test_only_the_missing_part_is_asked_again(self) -> None:
        with self.assertLogs("ev_price_data.osm", "INFO") as logs:
            self.assertEqual("done", self.ask(None, refused(), *[None] * 8))
        self.assertEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 2], self.asked)
        self.assertEqual([2, 10, *[2] * 7], self.pauses)
        self.assertEqual(
            "overpass.private.coffee/api/interpreter: part 2 of 9 refused, retry in 10 s, status 504, refused,"
            " 1 of 9 parts read, request 2",
            logs.records[1].getMessage(),
        )

    def test_refusals(self) -> None:
        answers = (refused(), refused(429, body=""), refused(pause=None), refused(pause=45), *[None] * 9)
        self.assertEqual("done", self.ask(*answers))
        self.assertEqual([10, 10, 10, 45], self.pauses[:4])

    def test_too_long_requested_pause(self) -> None:
        for first in (refused(429, pause=LONGEST_PAUSE_SECONDS + 1), failed(503)):
            with self.subTest(first=first):
                first.requested_pause = LONGEST_PAUSE_SECONDS + 1
                self.assertIn("(0 of 9 parts arrived, 1 requests)", self.ask(first))
                self.assertEqual([], self.pauses)

    def test_each_part_fails_otherwise_at_most_twice(self) -> None:
        for bad in (failed(), failed(None), failed(504), answer_with_remark(), "no JSON", [], answer(())):
            with self.subTest(bad=bad):
                # One failure for each of two parts is repeated, the second of one part is not.
                result = self.ask(None, bad, bad, *[None] * 6, bad)
                self.assertIn("(7 of 9 parts arrived, 10 requests)", result)
                self.assertEqual([2, 10, 10], self.pauses[:3])
        self.assertIn("The query failed: runtime error", self.ask(None, *[answer_with_remark()] * 9))

    def test_client_errors_are_not_repeated(self) -> None:
        self.assertIn("(1 of 9 parts arrived, 2 requests)", self.ask(None, failed(400)))
        self.assertEqual([2], self.pauses)

    def test_time_limit(self) -> None:
        result = self.ask(*[refused()] * 19)
        self.assertIn("not finished within 180 s, last problem: refused (0 of 9 parts arrived, 19 requests)", result)
        self.assertEqual([10] * 18, self.pauses)

    def test_time_limit_counts_the_requests(self) -> None:
        self.assertIn("not finished within 180 s (4 of 9 parts arrived", self.ask(*[None] * 4, lasting=50))

    def test_patiently_for_an_hour_and_slower_after_many_refusals(self) -> None:
        others = OthersDone()
        # 60 pauses of 10 s, then 50 of 60 s.
        result = self.ask(*[refused()] * 111, others_done=others)
        self.assertIn("not finished within 3600 s", result)
        self.assertEqual([10] * 110, self.pauses)
        self.assertEqual([50] * 50, others.waits)

    def test_patient_reading_goes_on_while_the_parts_arrive(self) -> None:
        others = OthersDone(set_at=1)
        answers = [refused()] * 61 + [None] * 9
        self.assertEqual("done", self.ask(*answers, others_done=others))
        self.assertEqual([50], others.waits)

    def test_first_failure_after_the_others_are_done_ends_the_reading(self) -> None:
        for last in (refused(), failed(), answer_with_remark()):
            with self.subTest(last=last):
                others = OthersDone(set_at=1)
                result = self.ask(*[refused()] * 60, refused(pause=40), None, last, others_done=others)
                self.assertIn("(1 of 9 parts arrived, 63 requests)", result)
                # The pause that the server asks for is kept all the same.
                self.assertEqual([40, 2], self.pauses[-2:])
                self.assertEqual([20], others.waits)

    def test_event_that_is_set_already(self) -> None:
        others = threading.Event()
        others.set()
        self.assertIn("(1 of 9 parts arrived, 2 requests)", self.ask(None, refused(), others_done=others))


def answer_with_remark() -> dict[str, Any]:
    return answer((node(),)) | {"remark": "runtime error: Query timed out"}


if __name__ == "__main__":
    unittest.main()
