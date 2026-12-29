import gzip
import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from ev_price_data.model import (
    EVERY_DAY,
    Approximate,
    ChargingPoint,
    ComponentKind,
    Conditions,
    Current,
    PriceComponent,
    RawTariff,
    Tariff,
    TariffUse,
    Tax,
)
from ev_price_data.prices import price_of
from ev_price_data.sources.netherlands import read_points

NOW = datetime(2026, 7, 1, 12, tzinfo=UTC)
CHANGED = "2026-06-30T10:00:00Z"
VAT = Decimal(21)

CONNECTOR = {
    "id": "1",
    "standard": "IEC_62196_T2_COMBO",
    "power_type": "DC",
    "max_voltage": 920,
    "max_amperage": 500,
    "max_electric_power": 150000,
    "tariff_ids": ["T1"],
}
EVSE = {
    "uid": "1",
    "evse_id": "NL*ABC*E1",
    "status": "AVAILABLE",
    "connectors": [CONNECTOR],
    "last_updated": CHANGED,
}
LOCATION = {
    "country_code": "NL",
    "party_id": "ABC",
    "id": "L1",
    "publish": True,
    "name": "Testplein",
    "coordinates": {"latitude": "52.0900", "longitude": "5.1200"},
    "operator": {"name": "Voorbeeld"},
    "evses": [EVSE],
}


def energy(price: Any = 0.5, **fields: Any) -> dict[str, Any]:
    return {"type": "ENERGY", "price": price, "vat": 21, "step_size": 1, **fields}


def per_hour(kind: str, price: Any, **fields: Any) -> dict[str, Any]:
    return {"type": kind, "price": price, "vat": 21, "step_size": 60, **fields}


def element(*components: dict[str, Any], **restrictions: Any) -> dict[str, Any]:
    return {"price_components": list(components), "restrictions": restrictions}


def tariff(*elements: dict[str, Any], **fields: Any) -> dict[str, Any]:
    defaults = {"country_code": "NL", "party_id": "ABC", "id": "T1", "currency": "EUR", "last_updated": CHANGED}
    return defaults | {"elements": list(elements)} | fields


class NetherlandsTest(unittest.TestCase):
    def read(self, locations: Any, tariffs: Any) -> list[ChargingPoint]:
        self.problems: Counter[str] = Counter()
        with tempfile.TemporaryDirectory() as directory:
            paths = Path(directory, "locations.json.gz"), Path(directory, "tariffs.json.gz")
            for path, content in zip(paths, (locations, tariffs), strict=True):
                path.write_bytes(gzip.compress(json.dumps(content).encode()))
            return list(read_points(*paths, self.problems))

    def point(self, *tariffs: dict[str, Any], connectors: Any = (CONNECTOR,), **fields: Any) -> ChargingPoint:
        """`fields` are those of the location."""
        [point] = self.read([LOCATION | {"evses": [EVSE | {"connectors": list(connectors)}]} | fields], list(tariffs))
        return point

    def tariff(self, *elements: dict[str, Any], **fields: Any) -> RawTariff:
        [result] = self.point(tariff(*elements, **fields)).tariffs
        return result

    def conditions(self, **restrictions: Any) -> Conditions:
        return self.tariff(element(energy(), **restrictions)).components[0].conditions

    def price(self, *tariffs: dict[str, Any], **fields: Any) -> Tariff | None:
        return price_of(self.point(*tariffs, **fields), NOW, {})


class PointTest(NetherlandsTest):
    def test_fields(self):
        self.assertEqual(
            ChargingPoint(
                source="ndw",
                country="NL",
                time_zone="Europe/Amsterdam",
                latitude=52.09,
                longitude=5.12,
                point_id="NL-ABC-L1",
                evse_id="NL*ABC*E1",
                operator="Voorbeeld",
                party="NL*ABC",
                site_name="Testplein",
                power_kw=150,
                current=Current.DC,
                updated=datetime(2026, 6, 30, 10, tzinfo=UTC),
            ),
            self.point(connectors=[CONNECTOR | {"tariff_ids": None}]),
        )

    def test_tesla_stays_recognisable(self):
        point = self.point(country_code="US", party_id="TSL", name="Breukelen, Netherlands", operator={"name": "Tesla"})
        self.assertEqual(("Tesla", "US*TSL", "US-TSL-L1"), (point.operator, point.party, point.point_id))

    def test_country_follows_the_position_and_not_the_operator(self):
        point = self.point(country_code="BE", country="BEL", time_zone="Africa/Lagos")
        self.assertEqual(("NL", "Europe/Amsterdam"), (point.country, point.time_zone))

    def test_missing_names(self):
        point = self.point(operator=None, name=" ")
        self.assertEqual((None, None), (point.operator, point.site_name))

    def test_places_near_the_border(self):
        for name, latitude, longitude, is_inside in (
            ("Vaals", 50.7715, 6.0170, True),
            ("Sittard", 51.0020, 5.9005, True),
            ("Sluis", 51.3083, 3.3860, True),
            ("Winterswijk", 51.9720, 6.7190, True),
            ("Bad Nieuweschans", 53.1788, 7.2157, True),
            ("Schiermonnikoog", 53.4800, 6.1600, True),
            ("Antwerpen", 51.2200, 4.4000, False),
            ("Gent", 51.0500, 3.7200, False),
            ("Hasselt", 50.9300, 5.3300, False),
            ("Aachen", 50.7760, 6.0840, False),
            ("Nordhorn", 52.4320, 7.0700, False),
            ("Borkum", 53.5850, 6.6700, False),
            ("no position", 0, 0, False),
        ):
            with self.subTest(name):
                coordinates = {"latitude": str(latitude), "longitude": str(longitude)}
                self.assertEqual(is_inside, len(self.read([LOCATION | {"coordinates": coordinates}], [])) == 1)

    def test_unusable_points_are_counted_and_skipped(self):
        def evse(**fields: Any) -> dict[str, Any]:
            return LOCATION | {"evses": [EVSE | fields]}

        locations = [
            LOCATION,
            LOCATION | {"publish": False},
            evse(status="REMOVED"),
            evse(status="PLANNED"),
            LOCATION | {"id": None},
            LOCATION | {"coordinates": None},
            LOCATION | {"coordinates": {"latitude": "x", "longitude": "5"}},
            LOCATION | {"coordinates": {"latitude": "NaN", "longitude": "5"}},
            LOCATION | {"evses": ["x"]},
            LOCATION | {"evses": "x"},
            LOCATION | {"evses": None},
            "x",
        ]
        self.assertEqual(1, len(self.read(locations, [])))
        self.assertEqual(
            {
                "point: not for publication": 1,
                "point: removed or planned": 2,
                "point: no ID": 1,
                "point: unreadable position": 2,
                "point: position not in the Netherlands": 1,
                "point: unreadable": 1,
                "location: unreadable": 2,
                "tariff: ID not in the file": 1,
            },
            self.problems,
        )

    def test_of_points_with_the_same_evse_id_the_newest_counts(self):
        def location(name: str, evse_id: str | None, changed: str) -> dict[str, Any]:
            return LOCATION | {"id": name, "evses": [EVSE | {"evse_id": evse_id, "last_updated": changed}]}

        points = self.read(
            [
                location("old", "NL*ABC*E1", "2026-01-01T00:00:00Z"),
                location("new", "nlabce1", "2026-03-01T00:00:00Z"),
                location("same", "NL*ABC*E1", "2026-03-01T00:00:00Z"),
                location("other", "NL*ABC*E2", "2026-01-01T00:00:00Z"),
                location("without", None, "2026-01-01T00:00:00Z"),
                location("without as well", None, "2026-01-01T00:00:00Z"),
            ],
            [],
        )
        self.assertEqual(
            ["NL-ABC-new", "NL-ABC-other", "NL-ABC-without", "NL-ABC-without as well"], [p.point_id for p in points]
        )
        self.assertEqual(2, self.problems["point: EVSE ID occurs twice"])

    def test_power(self):
        for power_type, volts, amperes, watts, expected in (
            ("AC_3_PHASE", 230, 32, 11000, 11),
            ("AC_3_PHASE", 230, 16, None, 11.04),
            ("AC_3_PHASE", 230, 16, 0, 11.04),
            ("AC_3_PHASE", 400, 16, None, 11.085),
            ("AC_2_PHASE", 230, 16, None, 7.36),
            ("AC_1_PHASE", 230, 16, None, 3.68),
            ("DC", 1000, 300, None, 300),
            ("DC", 400, 125, 50_000_000, 50),
            ("DC", 0, 0, None, None),
            ("DC", None, None, None, None),
        ):
            with self.subTest(power_type=power_type, volts=volts, amperes=amperes, watts=watts):
                connector = CONNECTOR | {
                    "power_type": power_type,
                    "max_voltage": volts,
                    "max_amperage": amperes,
                    "max_electric_power": watts,
                }
                power = self.point(connectors=[connector]).power_kw
                self.assertEqual(expected, power if power is None else round(power, 3))

    def test_strongest_connector_counts(self):
        ac = CONNECTOR | {"power_type": "AC_3_PHASE", "max_electric_power": 43000}
        for connectors in ([ac, CONNECTOR], [CONNECTOR, ac]):
            point = self.point(connectors=connectors)
            self.assertEqual((150, Current.DC), (point.power_kw, point.current))
        self.assertEqual(Current.AC, self.point(connectors=[ac]).current)
        point = self.point(connectors=[])
        self.assertEqual((None, None, ()), (point.power_kw, point.current, point.tariffs))

    def test_time_is_that_of_the_tariff_in_use(self):
        connectors = [CONNECTOR | {"tariff_ids": ["T1", "T2", "T3"]}]
        tariffs = [
            tariff(element(energy()), type=name, id=f"T{number}", last_updated=f"2026-0{number}-01T00:00:00")
            for number, name in enumerate(("AD_HOC_PAYMENT", None, "REGULAR"), 1)
        ]
        self.assertEqual(datetime(2026, 1, 1, tzinfo=UTC), self.point(*tariffs, connectors=connectors).updated)
        self.assertEqual(datetime(2026, 1, 1, tzinfo=UTC), self.point(tariffs[0]).updated)
        self.assertEqual(datetime(2026, 6, 30, 10, tzinfo=UTC), self.point().updated)


class PlaceholderTimeTest(NetherlandsTest):
    """NDW writes 0001-01-01 for a time that it does not know."""

    PLACEHOLDER = "0001-01-01T00:00:00Z"

    def test_time_of_a_change_is_unknown(self):
        evses = [EVSE | {"last_updated": self.PLACEHOLDER}]
        self.assertIsNone(self.point(tariff(element(energy()), last_updated=self.PLACEHOLDER), evses=evses).updated)
        # The time of the point stands in for that of the tariff.
        point = self.point(tariff(element(energy()), last_updated=self.PLACEHOLDER))
        self.assertEqual(datetime(2026, 6, 30, 10, tzinfo=UTC), point.updated)

    def test_start_of_validity_stays_valid(self):
        price = self.price(tariff(element(energy()), start_date_time=self.PLACEHOLDER))
        self.assertIsNotNone(price)


class ConnectorTest(NetherlandsTest):
    """Tariffs belong to connectors, but a price is shown for the whole point."""

    def price_with(self, *ids: list[str] | None) -> Tariff | None:
        tariffs = (
            tariff(element(energy(0.4)), id="T1"),
            tariff(element(energy(0.4)), id="T1 again"),
            tariff(element(energy(0.6)), id="T2"),
        )
        return self.price(*tariffs, connectors=[CONNECTOR | {"tariff_ids": i} for i in ids])

    def test_same_tariffs(self):
        self.assertIsNotNone(self.price_with(["T1"], ["T1"]))
        self.assertIsNotNone(self.price_with(["T1"], ["T1 again"]))

    def test_different_tariffs_make_the_price_unknown(self):
        for ids in ((["T1"], ["T2"]), (["T1"], None), (["T1"], ["T1", "T2"])):
            with self.subTest(ids):
                self.assertIsNone(self.price_with(*ids))
                self.assertEqual({"tariff: differs between the connectors of a point": 1}, self.problems)

    def test_missing_tariff_makes_the_price_unknown(self):
        self.assertIsNone(self.price_with(["T1", "T3"]))
        self.assertEqual({"tariff: ID not in the file": 1}, self.problems)

    def test_id_belongs_to_a_party(self):
        self.assertIsNone(self.price(tariff(element(energy()), party_id="XYZ")))


class TariffTest(NetherlandsTest):
    def test_components_keep_their_order_and_units(self):
        result = self.tariff(
            element({"type": "FLAT", "price": 1, "vat": 21, "step_size": 1}),
            element(energy(0.4083)),
            element(per_hour("TIME", 6), per_hour("PARKING_TIME", 12.0, step_size=900)),
        )
        self.assertEqual(
            (
                PriceComponent(ComponentKind.START, Decimal(1), VAT, tax=Tax.NET),
                PriceComponent(ComponentKind.ENERGY, Decimal("0.4083"), VAT, tax=Tax.NET),
                PriceComponent(ComponentKind.CHARGING, Decimal("0.1"), VAT, tax=Tax.NET, step_seconds=60),
                PriceComponent(ComponentKind.IDLE, Decimal("0.2"), VAT, tax=Tax.NET, step_seconds=900),
            ),
            result.components,
        )
        self.assertEqual(("EUR", frozenset()), (result.currency, result.unsupported))

    def test_price_without_vat_rate_is_unstated(self):
        components = self.tariff(element(energy(vat=None), energy(vat=0), energy(vat=21))).components
        self.assertEqual([Tax.UNSTATED, Tax.NET, Tax.NET], [c.tax for c in components])

    def price_of_party(self, party: str, *components: dict[str, Any]) -> Tariff | None:
        return price_of(self.point(tariff(element(*components), party_id=party), party_id=party), NOW, {})

    def assert_party_price(self, expected: str | None, party: str, *components: dict[str, Any]) -> None:
        result = self.price_of_party(party, *components)
        if expected is None:
            self.assertIsNone(result)
        else:
            assert result is not None
            self.assertEqual([Decimal(expected)], [p.price for p in result.prices])

    def test_amounts_that_include_vat_despite_the_stated_rate(self):
        self.assert_party_price("0.4235", "LNT", energy(0.4235))
        self.assert_party_price("0.4235", "LNT", energy(0.4235, vat=None))

    def test_operators_with_unconfirmed_amounts(self):
        for party in ("BPE", "CKE", "PFG", "LEV"):
            with self.subTest(party):
                self.assert_party_price(None, party, energy(0.5))

    def test_charging_card_price_is_approximate(self):
        regular = tariff(element(energy(0.3817)), party_id="NUO", type="REGULAR")
        result = price_of(self.point(regular, party_id="NUO"), NOW, {})
        assert result is not None
        self.assertEqual(Decimal("0.4619"), result.prices[0].price)
        self.assertEqual(Approximate.CARD, result.approximate)

    def test_amounts_without_rate_and_with_probable_roaming_surcharge(self):
        result = self.price_of_party("EFL", energy(0.5, vat=None))
        assert result is not None
        self.assertEqual(Decimal("0.605"), result.prices[0].price)
        self.assertEqual(Approximate.ROAMING, result.approximate)

    def test_efl_day_ahead_tariff_with_undated_fallback_is_unknown(self):
        day_ahead = tariff(
            element(energy(0.27, vat=None), start_date="2026-01-01", end_date="2026-01-02"),
            element(energy(0.73, vat=None)),
            party_id="EFL",
        )
        self.assertIsNone(price_of(self.point(day_ahead, party_id="EFL"), NOW, {}))
        # A replacement price that states its own start date is not a day-ahead fallback.
        replaced = tariff(
            element(energy(0.5, vat=None), start_date="2022-01-01", end_date="2025-01-01"),
            element(energy(0.6, vat=None), start_date="2025-01-01"),
            party_id="EFL",
        )
        result = price_of(self.point(replaced, party_id="EFL"), NOW, {})
        assert result is not None
        self.assertEqual(Decimal("0.726"), result.prices[0].price)
        # Other operators with a dated element and an undated price are unaffected.
        other = tariff(
            element(energy(0.27), start_date="2026-01-01", end_date="2026-01-02"),
            element(energy(0.5)),
            party_id="ABC",
        )
        result = price_of(self.point(other, party_id="ABC"), NOW, {})
        assert result is not None
        self.assertEqual(Decimal("0.605"), result.prices[0].price)

    def test_operators_with_net_amounts(self):
        for party in ("VLN", "ENE", "ECT", "505"):
            with self.subTest(party):
                self.assert_party_price("0.605", party, energy(0.5))

    def test_rate_of_zero_or_none_of_operators_known_to_state_net_amounts(self):
        for party in ("QWC", "SGM"):
            for rate in (0, None):
                with self.subTest(party=party, rate=rate):
                    self.assert_party_price("0.605", party, energy(0.5, vat=rate))
            self.assert_party_price(None, party, energy(0.5, vat=5))
        self.assert_party_price(None, "ABC", energy(0.5, vat=0))
        self.assert_party_price(None, "ABC", energy(0.5, vat=None))

    def test_rate_stated_as_a_fraction(self):
        self.assert_party_price("0.605", "TCB", energy(0.5, vat=0.21))

    def test_energy_price_limited_to_a_day_or_longer_is_unlimited(self):
        for seconds, minutes in ((86400, None), (100000, None), (86399, 1439)):
            with self.subTest(seconds):
                [component] = self.tariff(element(energy(), max_duration=seconds)).components
                self.assertEqual(minutes, component.conditions.until_minute)
        parked = self.tariff(element(per_hour("PARKING_TIME", 6), max_duration=86400)).components[0]
        self.assertEqual(1440, parked.conditions.until_minute)

    def test_use(self):
        for name, expected in {
            "AD_HOC_PAYMENT": TariffUse.AD_HOC,
            "REGULAR": TariffUse.REGULAR,
            "PROFILE_CHEAP": TariffUse.OTHER,
            None: TariffUse.UNSTATED,
        }.items():
            with self.subTest(name):
                self.assertEqual(expected, self.tariff(element(energy()), type=name).use)

    def test_validity(self):
        result = self.tariff(
            element(energy()), start_date_time="2026-01-01T00:00:00Z", end_date_time="2026-02-01T00:00:00"
        )
        self.assertEqual(
            (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)),
            (result.valid_from, result.valid_until),
        )

    def test_conditions(self):
        self.assertEqual(
            Conditions(
                days=frozenset({0, 6}),
                start=time(22),
                end=time(6),
                valid_from=date(2026, 1, 1),
                valid_until=date(2026, 2, 1),
                from_minute=60,
                until_minute=223,
                min_power=Decimal(0),
                max_power=Decimal("49.5"),
            ),
            self.conditions(
                day_of_week=["MONDAY", "SUNDAY"],
                start_time="22:00",
                end_time="06:00",
                start_date="2026-01-01",
                end_date="2026-02-01",
                min_duration=3600,
                max_duration=13400,
                min_power=0,
                max_power=49.5,
            ),
        )

    def test_end_date_of_vattenfall_is_the_last_day(self):
        """Others follow OCPI, where the end date is the first day without the price."""
        priced = element(energy(), start_date="2026-10-01", end_date="2026-12-31")
        one_day = element(energy(), start_date="2025-10-03", end_date="2025-10-03")
        for party, end, end_of_one_day in (
            ("NUO", date(2027, 1, 1), date(2025, 10, 4)),
            ("QPA", date(2026, 12, 31), date(2025, 10, 3)),
        ):
            with self.subTest(party):
                fields = {"party_id": party}
                [first, second] = self.point(tariff(priced, one_day, **fields), **fields).tariffs[0].components
                self.assertEqual((date(2026, 10, 1), end), (first.conditions.valid_from, first.conditions.valid_until))
                self.assertEqual(end_of_one_day, second.conditions.valid_until)

    def test_vattenfall_without_end_date(self):
        fields = {"party_id": "NUO"}
        [component] = self.point(tariff(element(energy(), start_date="2026-10-01"), **fields), **fields).tariffs[0].components
        self.assertEqual(Conditions(valid_from=date(2026, 10, 1)), component.conditions)
        last = tariff(element(energy(), end_date="9999-12-31"), **fields)
        [component] = self.point(last, **fields).tariffs[0].components
        self.assertEqual(date.max, component.conditions.valid_until)

    def test_no_restriction(self):
        self.assertEqual(Conditions(), self.conditions())
        self.assertEqual(Conditions(), self.conditions(min_kwh=None))
        self.assertEqual(EVERY_DAY, self.conditions(day_of_week=[]).days)
        [component] = self.tariff({"price_components": [energy()], "restrictions": None}).components
        self.assertEqual(Conditions(), component.conditions)

    def test_every_other_restriction_is_named(self):
        for name, value in {
            "min_kwh": 0,
            "max_kwh": 5,
            "max_current": 16,
            "invented": 0,
            "day_of_week": ["FEESTDAG"],
            "start_time": "dawn",
            "end_date": 5,
            "min_duration": "60",
            "max_duration": -1,
            "max_power": "x",
        }.items():
            with self.subTest(name):
                self.assertEqual(Conditions(other=frozenset({name})), self.conditions(**{name: value}))

    def test_unsupported_terms(self):
        for component, name in (
            ({"type": "CONGESTION_TIME", "price": 30, "vat": 21}, "CONGESTION_TIME"),
            (energy(step_size=1001), "step_size of ENERGY"),
        ):
            with self.subTest(name):
                self.assertEqual({name}, self.tariff(element(energy(), component)).unsupported)

    def test_small_blocks_of_energy_are_ignored(self):
        for step in (1, 100, 1000, None):
            with self.subTest(step):
                self.assertEqual(frozenset(), self.tariff(element(energy(step_size=step))).unsupported)

    def test_minimum_price(self):
        for stated, expected, tax in (
            ({"excl_vat": 1, "incl_vat": 1.21}, "1.21", Tax.GROSS),
            ({"excl_vat": 1}, "1", Tax.NET),
            ({}, None, Tax.NET),
        ):
            with self.subTest(stated):
                *_, minimum = self.tariff(element(energy()), min_price=stated).components
                self.assertEqual(ComponentKind.MINIMUM, minimum.kind)
                self.assertEqual((None if expected is None else Decimal(expected), tax), (minimum.price, minimum.tax))

    def test_reservations_are_left_out(self):
        result = self.tariff(element(energy(9), reservation="RESERVATION"), element(energy(0.4)))
        self.assertEqual([Decimal("0.4")], [c.price for c in result.components])

    def test_unreadable_price(self):
        for price in (None, "x", True, float("nan"), float("inf")):
            with self.subTest(price):
                self.assertIsNone(self.tariff(element(energy(price))).components[0].price)

    def test_unreadable_tariff_makes_the_price_unknown(self):
        for change in (
            {"elements": None},
            {"elements": ["x"]},
            {"elements": [{"price_components": [{}]}]},
            {"start_date_time": "x"},
        ):
            with self.subTest(change):
                self.assertIsNone(self.price(tariff(element(energy())) | change))
                self.assertEqual({"tariff: unreadable": 1}, self.problems)

    def test_tariff_without_id_is_counted(self):
        self.point(tariff(element(energy())), {"id": "T2"}, "x")  # type: ignore[arg-type]
        self.assertEqual({"tariff: no ID": 2}, self.problems)

    def test_price_including_vat(self):
        price = self.price(tariff(element(energy(0.5), per_hour("PARKING_TIME", 6))))
        assert price is not None
        self.assertEqual([Decimal("0.605")], [p.price for p in price.prices])
        self.assertEqual([(ComponentKind.IDLE, Decimal("0.121"))], [(f.kind, f.price) for f in price.fees])


if __name__ == "__main__":
    unittest.main()
