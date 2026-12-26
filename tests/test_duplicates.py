import math
import random
import unittest
from collections import Counter

from ev_price_data.duplicates import without_covered_register_entries, without_duplicates
from ev_price_data.model import ChargingPoint, Site
from ev_price_data.sites import build_sites

from .examples import NOW, UNITS_PER_EURO, point, tariff

METRE = 180 / math.pi / 6_371_009
"""One metre to the north, in degrees."""
PRICE = tariff("0.49")


def kept(*points: ChargingPoint) -> list[ChargingPoint]:
    return list(without_duplicates(points, Counter()))


class SameIdTest(unittest.TestCase):
    def test_first_source_is_kept(self):
        direct = point(source="direct", evse_id="DE*ABC*E1*1")
        export = point(source="export", evse_id="DEABCE11", latitude=48.2)
        problems: Counter[str] = Counter()
        self.assertEqual([direct], list(without_duplicates([direct, export], problems)))
        self.assertEqual({"point: also in a preferred source": 1}, problems)
        self.assertEqual([export], kept(export, direct))

    def test_parts_of_a_source_count_as_sources(self):
        first, second = (point(sub_source=part, evse_id="DE*ABC*E1") for part in ("a", "b"))
        self.assertEqual([first], kept(first, second))

    def test_shared_point_id(self):
        points = [point(point_id="NL-ABC-1", evse_id=f"NL*ABC*E{n}") for n in range(3)]
        other = point(source="other", point_id="NL-ABC-1", evse_id="NL*ABC*E9")
        self.assertEqual([*points, other], kept(*points, other))

    def test_without_evse_id(self):
        points = [point(), point(evse_id="*"), point(source="other"), point(source="other", evse_id="*")]
        self.assertEqual(points, kept(*points))

    def test_same_source(self):
        points = [point(evse_id="DE*ABC*E1"), point(evse_id="DE*ABC*E1", latitude=48.2)]
        self.assertEqual(points, kept(*points))


class RegisterTest(unittest.TestCase):
    def remaining(self, *points: ChargingPoint, registers: tuple[str, ...] = ("register",)) -> list[Site]:
        self.problems: Counter[str] = Counter()
        return without_covered_register_entries(build_sites(points, NOW, UNITS_PER_EURO), registers, self.problems)

    def sources(self, *points: ChargingPoint, registers: tuple[str, ...] = ("register",)) -> set[str]:
        return {c.source_key for site in self.remaining(*points, registers=registers) for c in site.classes}

    def test_near_a_price_of_the_same_speed(self):
        priced = point(PRICE, power_kw=150, operator="A")
        for metres, sources in ((0, {"test"}), (97, {"test"}), (103, {"test", "register"})):
            with self.subTest(metres):
                entry = point(source="register", power_kw=50, latitude=priced.latitude + metres * METRE)
                self.assertEqual(sources, self.sources(priced, entry))
                self.assertEqual(int(len(sources) == 1), self.problems.total())

    def test_other_speed(self):
        priced = point(PRICE, power_kw=150)
        for power in (22, None):
            with self.subTest(power):
                self.assertEqual({"test", "register"}, self.sources(priced, point(source="register", power_kw=power)))

    def test_only_the_covered_class_of_a_site_is_left_out(self):
        register = [point(source="register", operator="R", power_kw=power) for power in (150, 22, 22)]
        [_, site] = self.remaining(point(PRICE, power_kw=11, operator="A"), *register)
        self.assertEqual([(150, 1)], [(c.power_kw, c.points) for c in site.classes])
        self.assertEqual(2, self.problems.total())

    def test_only_unpriced_entries_of_registers(self):
        priced = point(PRICE)
        self.assertEqual({"test", "other"}, self.sources(priced, point(source="other")))
        self.assertEqual({"test", "register"}, self.sources(priced, point(PRICE, source="register", operator="R")))
        self.assertEqual(
            {"test", "ocpdb/a"},
            self.sources(
                priced,
                point(source="ocpdb", sub_source="a"),
                point(source="ocpdb", sub_source="b"),
                registers=("ocpdb/b",),
            ),
        )

    def test_unpriced_neighbour_does_not_count(self):
        self.assertEqual({"test", "register"}, self.sources(point(), point(source="register")))
        self.assertEqual({"test", "register"}, self.sources(point(tariff("0")), point(source="register")))

    def yielding(self, *points: ChargingPoint) -> list[str]:
        """The sources left, with `bnetza` also yielding to chargers without a price."""
        sites = without_covered_register_entries(
            build_sites(points, NOW, UNITS_PER_EURO), ("osm", "bnetza"), Counter(), ("bnetza",)
        )
        return sorted(c.source_key for site in sites for c in site.classes)

    def test_register_covered_by_unpriced_charger_of_the_same_speed(self):
        entry = point(source="bnetza", power_kw=22, operator="R")
        for metres, left in ((0, ["test"]), (97, ["test"]), (103, ["bnetza", "test"])):
            with self.subTest(metres):
                other = point(power_kw=11, latitude=entry.latitude + metres * METRE, operator="A")
                self.assertEqual(left, self.yielding(entry, other))
        self.assertEqual(["bnetza", "test"], self.yielding(entry, point(power_kw=150, operator="A")))
        self.assertEqual(["test"], self.yielding(entry, point(PRICE, power_kw=11, operator="A")))
        # In the same site as well.
        self.assertEqual(["test"], self.yielding(entry, point(power_kw=22, operator="R")))

    def test_entries_of_one_register_do_not_remove_each_other(self):
        entries = [point(source="bnetza", operator=name) for name in ("A", "A", "B")]
        self.assertEqual(["bnetza", "bnetza"], self.yielding(*entries))

    def test_only_the_named_register_is_covered_by_unpriced_chargers(self):
        osm = point(source="osm", operator="O")
        self.assertEqual(["osm", "test"], self.yielding(osm, point(operator="A")))
        # Where two registers meet, the other one stays.
        for operator in ("O", "R"):
            self.assertEqual(["osm"], self.yielding(osm, point(source="bnetza", operator=operator)))

    def test_same_result_as_comparing_all_pairs(self):
        numbers = random.Random(1)
        # The 180th meridian and the pole are places at which a grid of degrees would fail.
        for latitude, longitude in ((0, 0), (48, 11), (70, 180), (89.9995, 0)):
            with self.subTest(latitude=latitude, longitude=longitude):

                def near(count: int, *tariffs, **fields):
                    for n in range(count):
                        east = longitude + numbers.uniform(-500, 500) * METRE / math.cos(math.radians(latitude))
                        yield point(
                            *tariffs,
                            latitude=min(latitude + numbers.uniform(-500, 500) * METRE, 90),
                            longitude=(east + 180) % 360 - 180,
                            operator=str(n),
                            **fields,
                        )

                priced, entries = list(near(30, PRICE)), list(near(200, source="register"))
                sites = build_sites(entries, NOW, UNITS_PER_EURO)
                expected = [s for s in sites if all(_metres(s, p) > 100 for p in priced)]
                result = self.remaining(*priced, *entries)
                self.assertTrue(0 < len(expected) < len(sites))
                self.assertEqual(expected, [s for s in result if s.classes[0].source_key == "register"])


def _metres(a: Site, b: ChargingPoint) -> float:
    lat1, lat2 = math.radians(a.latitude), math.radians(round(b.latitude, 5))
    half_lon = math.radians(round(b.longitude, 5) - a.longitude) / 2
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(half_lon) ** 2
    return 2 * 6_371_009 * math.asin(math.sqrt(h))


if __name__ == "__main__":
    unittest.main()
