import json
import re
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from typing import Any

from ev_price_data.model import ChargingPoint
from ev_price_data.prices import price_of
from ev_price_data.sources import czechia
from ev_price_data.tesla import without_tesla

from .examples import NOW, UNITS_PER_EURO
from .test_italy import answer, node

STRIPS = len(czechia.QUERIES)


class CzechiaTest(unittest.TestCase):
    def read(self, *elements: dict[str, Any]) -> list[ChargingPoint]:
        """The points of the given elements, without those that fill the other strips."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        answers = [answer(elements), *(answer((node(1000 + n),)) for n in range(1, STRIPS))]
        paths = [Path(directory.name, f"{number}.json") for number in range(STRIPS)]
        for path, content in zip(paths, answers):
            path.write_text(json.dumps(content), encoding="utf-8")
        points = czechia.read_points(paths, Counter())
        return [p for p in points if int(p.point_id.partition("/")[2]) < 1000]

    def test_point(self) -> None:
        [point] = self.read(node(operator="ČEZ", socket__type2="1", socket__type2__output="22 kW"))
        self.assertEqual(
            ("osm_cz", "CZ", "Europe/Prague", "ČEZ", 22),
            (point.source, point.country, point.time_zone, point.operator, point.power_kw),
        )

    def test_no_price_even_if_the_tags_state_one(self) -> None:
        for tags in (
            {"fee": "yes", "charge": "8 CZK/kWh"},
            {"fee": "no"},
            {"socket__type2": "1", "socket__type2__charge": "0.35 EUR/kWh", "socket__type2__fee": "yes"},
            {"charge": "0", "charge__conditional": "9 CZK/min @ (stay > 2 hours)"},
        ):
            with self.subTest(tags=tags):
                [point] = self.read(node(**tags))
                self.assertFalse(point.tariffs)
                self.assertIsNone(price_of(point, NOW, UNITS_PER_EURO))

    def test_tesla(self) -> None:
        points = self.read(
            node(1, operator="Tesla Czech Republic, s.r.o."), node(2, operator="TESLA Blatná, a.s.")
        )
        self.assertEqual(["node/2"], [p.point_id for p in without_tesla(points, Counter())])

    def test_strips_cover_czechia(self) -> None:
        boxes = [
            [float(edge) for edge in re.search(r"\(([\d.]+),([\d.]+),([\d.]+),([\d.]+)\)", query).groups()]
            for query in czechia.QUERIES
        ]
        self.assertLessEqual(boxes[0][0], 48.55)
        self.assertGreaterEqual(boxes[-1][2], 51.06)
        for number, (south, west, north, east) in enumerate(boxes):
            self.assertLess(south, north)
            self.assertLessEqual(west, 12.09)
            self.assertGreaterEqual(east, 18.86)
            if number:
                self.assertEqual(boxes[number - 1][2], south)


if __name__ == "__main__":
    unittest.main()
