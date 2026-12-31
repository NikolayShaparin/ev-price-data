import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ev_price_data.model import ChargingPoint, ComponentKind, Current, Fee, Tariff
from ev_price_data.prices import price_of
from ev_price_data.sources import tii
from ev_price_data.tesla import without_tesla

NOW = datetime(2026, 7, 1, 12, tzinfo=UTC)
CHANGED = "2026-06-30T10:00:00Z"
SEEN = "2026-06-29T08:00:00Z"

CONNECTOR = {
    "power_type": "DC",
    "max_voltage": 920,
    "max_amperage": 500,
    "max_electric_power": 150000,
    "tariff_ids": ["T1"],
    "last_updated": SEEN,
}
EVSE = {"uid": "1", "evse_id": "IE*ESB*E1", "connectors": [CONNECTOR], "last_updated": SEEN}
DUBLIN = {"latitude": "53.349800", "longitude": "-6.260300"}


def location(*evses: Any, party: str = "ESB", **fields: Any) -> dict[str, Any]:
    defaults = {
        "country_code": "IE",
        "party_id": party,
        "name": "Example Street",
        "coordinates": DUBLIN,
        "operator": {"name": "Example"},
        "time_zone": "Europe/London",
        "evses": list(evses),
        "last_updated": SEEN,
    }
    return defaults | fields


def energy(price: Any, **fields: Any) -> dict[str, Any]:
    return {"type": "ENERGY", "price": price, "vat": None, "step_size": 1} | fields


def per_hour(kind: str, price: Any) -> dict[str, Any]:
    return {"type": kind, "price": price, "vat": None, "step_size": 60}


def element(*components: dict[str, Any], **restrictions: Any) -> dict[str, Any]:
    return {"price_components": list(components), "restrictions": restrictions or None}


def tariff(*elements: dict[str, Any], party: str = "ESB", **fields: Any) -> dict[str, Any]:
    """Without type and VAT statement, as most are."""
    defaults = {
        "country_code": "IE",
        "party_id": party,
        "id": "T1",
        "currency": "EUR",
        "type": None,
        "min_price": None,
        "elements": list(elements) or [element(energy(0.78))],
        "start_date_time": None,
        "end_date_time": None,
        "last_updated": CHANGED,
    }
    return defaults | fields


class TiiTest(unittest.TestCase):
    def files(self, locations: Any, tariffs: Any) -> tuple[Path, Path]:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        paths = Path(directory.name, "locations.json"), Path(directory.name, "tariffs.json")
        for path, name, content in zip(paths, ("locations", "tariffs"), (locations, tariffs), strict=True):
            path.write_text(json.dumps({"cpo": [{"idro_id": "IE-X", name: list(content)}]}), encoding="utf-8")
        return paths

    def read(self, locations: Any, tariffs: Any = None) -> list[ChargingPoint]:
        """Without `tariffs`, the one that `CONNECTOR` names is there."""
        tariffs = [tariff()] if tariffs is None else tariffs
        self.problems: Counter[str] = Counter()
        return list(tii.read_points(*self.files(locations, tariffs), self.problems))

    def point(self, *tariffs: dict[str, Any], connectors: Any = (CONNECTOR,), **fields: Any) -> ChargingPoint:
        """`fields` are those of `location`."""
        [point] = self.read([location(EVSE | {"connectors": list(connectors)}, **fields)], tariffs)
        return point

    def price(self, *tariffs: dict[str, Any], **fields: Any) -> Tariff | None:
        return price_of(self.point(*tariffs, **fields), NOW, {})

    def energy_price(self, *tariffs: dict[str, Any], **fields: Any) -> Decimal | None:
        """The only energy price, None if the price is unknown."""
        found = self.price(*tariffs, **fields)
        if found is None:
            return None
        [result] = found.prices
        return result.price


class PointTest(TiiTest):
    def test_fields(self):
        self.assertEqual(
            ChargingPoint(
                source="tii",
                country="IE",
                time_zone="Europe/Dublin",
                latitude=53.3498,
                longitude=-6.2603,
                evse_id="IE*ESB*E1",
                operator="Example",
                party="IE*ESB",
                site_name="Example Street",
                power_kw=150,
                current=Current.DC,
                updated=datetime(2026, 6, 29, 8, tzinfo=UTC),
            ),
            self.point(connectors=[CONNECTOR | {"tariff_ids": None}]),
        )

    def test_time_of_the_change_is_that_of_the_price(self):
        self.assertEqual(datetime(2026, 6, 30, 10, tzinfo=UTC), self.point(tariff()).updated)

    def test_time_zone_of_the_file_is_not_used(self):
        for stated in ("Europe/London", "Europe/Amsterdam", "UTC", None):
            with self.subTest(stated):
                self.assertEqual("Europe/Dublin", self.point(time_zone=stated).time_zone)

    def test_tesla_is_recognised(self):
        point = self.point(party="TSL", operator={"name": "Tesla"})
        self.assertEqual([], list(without_tesla([point], Counter())))

    def test_position_outside(self):
        for name, latitude, longitude, is_inside in (
            ("Mizen Head", 51.45, -9.82, True),
            ("Malin Head", 55.37, -7.37, True),
            ("Dingle", 52.14, -10.27, True),
            ("Holyhead", 53.31, -4.63, False),
            ("Glasgow", 55.86, -4.25, False),
            ("swapped", -6.26, 53.35, False),
            ("zero", 0, 0, False),
        ):
            with self.subTest(name):
                entry = location(EVSE, coordinates={"latitude": str(latitude), "longitude": str(longitude)})
                self.assertEqual(is_inside, bool(self.read([entry])))
                self.assertEqual({} if is_inside else {"point: position not in Ireland": 1}, self.problems)

    def test_unreadable_entries_are_left_out(self):
        for name, entry, problem in (
            ("location", 1, "location: unreadable"),
            ("point", location("E1"), "point: unreadable"),
            ("no party", location(EVSE, party_id=None), "point: no operator"),
            ("no country code", location(EVSE, country_code=""), "point: no operator"),
            ("no position", location(EVSE, coordinates=None), "point: unreadable position"),
            ("text", location(EVSE, coordinates={"latitude": "a", "longitude": "b"}), "point: unreadable position"),
        ):
            with self.subTest(name):
                other = location(EVSE | {"evse_id": "IE*ESB*E2"})
                self.assertEqual(1, len(self.read([entry, other])))
                self.assertEqual({problem: 1}, self.problems)

    def test_removed_and_planned_points(self):
        for status, kept in (("REMOVED", 0), ("PLANNED", 0), ("AVAILABLE", 1), ("OUTOFORDER", 1), (None, 1)):
            with self.subTest(status):
                self.assertEqual(kept, len(self.read([location(EVSE | {"status": status})])))
                self.assertEqual({} if kept else {"point: removed or planned": 1}, self.problems)

    def test_the_newer_entry_of_an_evse_id_counts(self):
        old = EVSE | {"last_updated": "2026-01-01T00:00:00Z"}
        for entries in ((old, EVSE), (EVSE, old)):
            with self.subTest(entries[0]["last_updated"]):
                [point] = self.read([location(e, name=e["last_updated"]) for e in entries])
                self.assertEqual(SEEN, point.site_name)
                self.assertEqual({"point: EVSE ID occurs twice": 1}, self.problems)

    def test_newer_removed_entry_takes_the_older_one_with_it(self):
        old = EVSE | {"last_updated": "2026-01-01T00:00:00Z"}
        self.assertEqual([], self.read([location(old), location(EVSE | {"status": "REMOVED"})]))

    def test_operator_without_a_list(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        locations, tariffs = Path(directory.name, "l.json"), Path(directory.name, "t.json")
        locations.write_text(json.dumps({"cpo": [{}, {"locations": [location(EVSE)]}]}), encoding="utf-8")
        tariffs.write_text(json.dumps({"cpo": [{"tariffs": [tariff()]}]}), encoding="utf-8")
        problems: Counter[str] = Counter()
        self.assertEqual(1, len(list(tii.read_points(locations, tariffs, problems))))
        self.assertEqual({"operator: no list of locations": 1}, problems)

    def test_file_without_operators_is_refused(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name, "x.json")
        for content in ([], {}, {"cpo": {}}):
            with self.subTest(content):
                path.write_text(json.dumps(content), encoding="utf-8")
                with self.assertRaises(ValueError):
                    list(tii.read_points(path, path, Counter()))


class PowerTest(TiiTest):
    def power(self, power_type: str, voltage: Any, amperage: Any, stated: Any = None) -> float | None:
        connector = CONNECTOR | {
            "power_type": power_type,
            "max_voltage": voltage,
            "max_amperage": amperage,
            "max_electric_power": stated,
        }
        power = self.point(connectors=[connector]).power_kw
        return None if power is None else round(power, 2)

    def test_from_voltage_and_current(self):
        for power_type, voltage, amperage, expected in (
            ("DC", 500, 200, 100),
            ("AC_1_PHASE", 230, 32, 7.36),
            ("AC_3_PHASE", 230, 32, 22.08),
            ("AC_3_PHASE", 250, 32, 24),
            ("AC_3_PHASE", 400, 32, 22.17),
            ("AC_2_PHASE", 230, 32, None),
        ):
            with self.subTest((power_type, voltage, amperage)):
                self.assertEqual(expected, self.power(power_type, voltage, amperage))

    def test_implausible(self):
        for voltage, amperage, expected in (
            (1000, 1000, 1000),
            (1000, 1001, None),
            (10, 100, 1),
            (9, 100, None),
            (0, 100, None),
            (-500, -200, None),
            (None, 200, None),
            (500, None, None),
            ("a", 200, None),
        ):
            with self.subTest((voltage, amperage)):
                self.assertEqual(expected, self.power("DC", voltage, amperage))

    def test_stated_power_goes_first(self):
        self.assertEqual(50, self.power("DC", 500, 200, stated=50000))
        self.assertIsNone(self.power("DC", 500, 200, stated=0))


class OperatorTest(TiiTest):
    def test_each_listed_operator(self):
        ac = {"power_type": "AC_3_PHASE", "max_electric_power": 22000}
        for party, net, fields, expected in (
            ("ESB", 0.66, ac, "0.7194"),
            ("ESB", 0.78, {}, "0.8502"),
            ("LDL", 0.56, ac, "0.6104"),
            ("LDL", 0.58, {}, "0.6322"),
            ("IOY", 0.74, {}, "0.8066"),
            ("CKE", 0.63, {}, "0.6867"),
        ):
            with self.subTest((party, net)):
                found = self.energy_price(
                    tariff(element(energy(net)), party=party), party=party, connectors=[CONNECTOR | fields]
                )
                self.assertEqual(Decimal(expected), found)

    def test_operator_not_listed(self):
        point = self.point(tariff(party="EPO"), party="EPO")
        self.assertEqual(((), "Example"), (point.tariffs, point.operator))
        self.assertEqual({"tariff: operator not on the list": 1}, self.problems)

    def test_tariff_that_states_vat_included(self):
        self.assertIsNone(self.price(tariff(tax_included="YES")))
        self.assertEqual({"tariff: states VAT included, unlike the operator's others": 1}, self.problems)
        self.assertEqual(Decimal("0.8502"), self.energy_price(tariff(tax_included="NO")))

    def test_fees_of_ionity(self):
        """The blocking fee is taxed at 23%. The marked tariff and the regular one have equal amounts."""
        elements = element(energy(0.74)), element(per_hour("TIME", 4.88), min_duration=3600)
        tariffs = [
            tariff(*elements, party="IOY", type="AD_HOC_PAYMENT"),
            tariff(*elements, party="IOY", type="REGULAR", id="T2"),
        ]
        found = self.price(*tariffs, party="IOY", connectors=[CONNECTOR | {"tariff_ids": ["T1", "T2"]}])
        self.assertEqual((Fee(ComponentKind.CHARGING, Decimal("0.1000"), 60),), found.fees)


class TariffTest(TiiTest):
    def assert_unknown(self, *tariffs: dict[str, Any], **fields: Any) -> None:
        self.assertIsNone(self.price(*tariffs, **fields))

    def test_missing_id(self):
        self.assert_unknown()
        self.assertEqual({"tariff: ID not in the file or not unique": 1}, self.problems)

    def test_id_that_occurs_twice(self):
        self.assert_unknown(tariff(), tariff())
        self.assertEqual({"tariff: ID occurs twice": 1, "tariff: ID not in the file or not unique": 1}, self.problems)

    def test_tariff_of_another_party(self):
        self.assert_unknown(tariff(party="LDL"))

    def test_unreadable(self):
        for name, fields in (
            ("no elements", {"elements": None}),
            ("no type of price", {"elements": [{"price_components": [{}]}]}),
            ("validity", {"end_date_time": "soon"}),
            ("statement on VAT", {"tax_included": "N/A"}),
            ("currency", {"currency": "SEK"}),
            ("minimum", {"min_price": 1}),
        ):
            with self.subTest(name):
                self.assert_unknown(tariff(**fields))
                self.assertEqual(1, self.problems["tariff: unreadable"])

    def test_terms_that_cannot_be_published(self):
        for name, elements in (
            ("minimum energy", [element(energy(0.78), min_kwh=5)]),
            ("energy after some time", [element(energy(0.78), min_duration=3600)]),
            ("free", [element(energy(0))]),
            ("no tariff element", [element()]),
        ):
            with self.subTest(name):
                self.assert_unknown(tariff(*elements))

    def test_minimum_price(self):
        found = self.price(tariff(min_price={"excl_vat": 1, "incl_vat": 1.09}))
        self.assertEqual((Fee(ComponentKind.MINIMUM, Decimal("1.0900")),), found.fees)

    def test_reservation_is_no_price_of_charging(self):
        elements = element(energy(5), reservation="RESERVATION"), element(energy(0.78), reservation=None)
        self.assertEqual(Decimal("0.8502"), self.energy_price(tariff(*elements)))


class DataTimeTest(TiiTest):
    def test_newest_change_of_all_entries(self):
        newest = "2026-06-30T23:00:00Z"
        for name, entry, tariffs in (
            ("location", location(EVSE, last_updated=newest), [tariff()]),
            ("point", location(EVSE | {"last_updated": newest}), [tariff()]),
            ("connector", location(EVSE | {"connectors": [CONNECTOR | {"last_updated": newest}]}), [tariff()]),
            ("tariff", location(EVSE), [tariff(last_updated=newest)]),
        ):
            with self.subTest(name):
                self.assertEqual(datetime(2026, 6, 30, 23, tzinfo=UTC), tii.data_time(*self.files([entry], tariffs)))

    def test_no_time_at_all(self):
        bare = location(EVSE | {"last_updated": None, "connectors": []}, last_updated="0001-01-01T00:00:00Z")
        with self.assertRaises(ValueError):
            tii.data_time(*self.files([bare], []))


if __name__ == "__main__":
    unittest.main()
