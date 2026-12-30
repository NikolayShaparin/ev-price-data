import unittest
from dataclasses import replace
from datetime import UTC, datetime, time
from decimal import Decimal

from ev_price_data.model import ChargingPoint, Conditions, Current, Site, normalise_evse_id
from ev_price_data.sites import build_sites

from .examples import NOW, UNITS_PER_EURO, component, point, tariff


def sites(*points: ChargingPoint) -> list[Site]:
    return build_sites(points, NOW, UNITS_PER_EURO)


class ModelTest(unittest.TestCase):
    def test_evse_ids_match_without_separators(self):
        self.assertEqual("DEABCE11", normalise_evse_id("DE*ABC*E1*1"))
        self.assertEqual("DEABCE11", point(evse_id="de-abc-e1 1").matching_id)
        self.assertIsNone(point(evse_id="*").matching_id)
        self.assertIsNone(point().matching_id)

    def test_invalid_values_are_rejected(self):
        no_zone = datetime(2026, 1, 1)
        for name, value in {"latitude": 91, "longitude": float("nan"), "source": "a/b", "updated": no_zone}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                point(**{name: value})
        with self.assertRaises(ValueError):
            Conditions(days=frozenset())
        with self.assertRaises(ValueError):
            tariff("0.49", valid_from=no_zone)


class BuildSitesTest(unittest.TestCase):
    def test_slow_and_fast_points_of_one_site(self):
        [site] = sites(
            point(tariff("0.49"), power_kw=22, current=Current.AC, operator="A", point_id="1"),
            point(tariff("0.69"), power_kw=150, current=Current.DC, operator="a ", point_id="3"),
            point(tariff("0.69"), power_kw=150, current=Current.DC, operator="A", point_id="2"),
        )
        self.assertEqual("A", site.operator)
        self.assertEqual(
            [(150, 2, ("2", "3"), Decimal("0.69")), (22, 1, ("1",), Decimal("0.49"))],
            [(c.power_kw, c.points, c.point_ids, c.tariff and c.tariff.prices[0].price) for c in site.classes],
        )

    def test_operators_and_positions_are_separate_sites(self):
        self.assertEqual(3, len(sites(point(operator="A"), point(operator="B"), point(operator="A", latitude=48.2))))

    def test_points_that_differ_in_price_or_source_are_separate_classes(self):
        [site] = sites(point(tariff("0.49")), point(tariff("0.59")), point(), point(sub_source="x"))
        self.assertEqual(4, len(site.classes))

    def test_order_of_the_points_does_not_matter(self):
        points = [
            point(tariff("0.49"), operator="A", site_name="x"),
            point(tariff("0.59"), operator="a", site_name="y"),
            point(operator="B", latitude=48.2),
        ]
        self.assertEqual(sites(*points), sites(*reversed(points)))

    def test_oldest_time_counts(self):
        old, new = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)
        self.assertEqual(old, sites(point(updated=new), point(updated=old))[0].classes[0].updated)
        self.assertIsNone(sites(point(updated=new), point())[0].classes[0].updated)

    def test_code_replaces_missing_operator_name(self):
        self.assertEqual("DE*ABC", sites(point(operator=" ", party="DE*ABC"))[0].operator)
        self.assertIsNone(sites(point())[0].operator)

    def test_speed(self):
        for power in (None, 0, 22, 43, 49.9, 50, 350):
            is_fast = power in (50, 350)
            with self.subTest(power):
                [site] = sites(point(tariff("0.49"), power_kw=power))
                self.assertEqual(is_fast, site.classes[0].is_fast)
                self.assertEqual(is_fast, site.has_priced_fast_class)

    def test_fast_class_without_price(self):
        [site] = sites(point(tariff("0.49"), power_kw=22), point(power_kw=150))
        self.assertFalse(site.has_priced_fast_class)

    def test_unknown_power(self):
        for power in (0, 0.04, -1, float("inf"), float("nan")):
            with self.subTest(power):
                self.assertIsNone(sites(point(power_kw=power))[0].classes[0].power_kw)

    def test_price_that_depends_on_the_power_of_the_point(self):
        split = tariff(component("0.29", max_power=Decimal(49)), component("0.39", min_power=Decimal(50)))
        [site] = sites(point(split, power_kw=22), point(split, power_kw=150))
        self.assertEqual([None, Decimal("0.29")], [c.tariff and c.tariff.prices[0].price for c in site.classes])

    def test_contradictory_time_zones(self):
        always, daytime = tariff("0.49"), tariff(component("0.59", start=time(8)))
        berlin = [point(always, power_kw=22), point(daytime, power_kw=50)]
        london = point(daytime, power_kw=150, time_zone="Europe/London")
        [site] = sites(london, *berlin)
        self.assertEqual("Europe/Berlin", site.time_zone)
        self.assertEqual([None, None, "0.4900"], [c.tariff and str(c.tariff.prices[0].price) for c in site.classes])

    def test_lone_surrogates_in_names(self):
        [site] = sites(point(operator="A\ud800", site_name="x\udfff"), point(operator="A"))
        self.assertEqual(("A", "x"), (site.operator, site.name))
        self.assertEqual("DE*ABC", sites(point(operator="\ud800", party="DE*ABC"))[0].operator)

    def test_broken_characters_in_names(self):
        [site] = sites(*(point(operator="A", site_name=name) for name in ("H√¥tel", "Hôtel", "Aire")))
        self.assertEqual("Hôtel", site.name)
        self.assertIsNone(sites(point(site_name="&nbsp;"))[0].name)

    def test_no_negative_zero(self):
        [site] = sites(point(longitude=-0.000001))
        self.assertEqual("0.0", str(site.longitude))


class SecondarySourceTest(unittest.TestCase):
    def test_operator_and_name_come_from_secondary_sources_only_without_others(self):
        other = point(operator="Aral pulse", site_name="Lidl")
        entries = [point(source="bnetza", operator="Aral Pulse", site_name="6597_Lidl") for _ in range(2)]
        [site] = build_sites([other, *entries], NOW, UNITS_PER_EURO, secondary=("bnetza",))
        self.assertEqual(("Aral pulse", "Lidl"), (site.operator, site.name))
        [site] = build_sites([replace(other, site_name=None), *entries], NOW, UNITS_PER_EURO, secondary=("bnetza",))
        self.assertEqual(("Aral pulse", "6597_Lidl"), (site.operator, site.name))

if __name__ == "__main__":
    unittest.main()
