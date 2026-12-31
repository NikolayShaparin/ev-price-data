import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import call, patch

from ev_price_data.model import (
    ChargingPoint,
    ComponentKind,
    Conditions,
    Current,
    EnergyPrice,
    Fee,
    PriceComponent,
    RawTariff,
    Tariff,
    TariffUse,
    Tax,
    Window,
)
from ev_price_data.prices import price_of
from ev_price_data.sources import finland
from ev_price_data.tesla import without_tesla

NOW = datetime(2026, 7, 1, 12, tzinfo=UTC)
CHANGED = "2026-06-30T10:00:00.000Z"

CONNECTOR = {
    "powerType": "DC",
    "standard": "IEC_62196_T2_COMBO",
    "maxVoltage": 920,
    "maxAmperage": 500,
    "maxElectricPower": 150000,
    "tariffIds": ["T1"],
}
EVSE = {"id": "FI*ABC*E1", "connectors": [CONNECTOR], "modifiedAt": "2026-06-29T08:00:00.000Z"}
OPERATOR = {"id": "FI*ABC", "partyId": "ABC", "countryCode": "FI", "details": {"name": "Esimerkki"}}


def location(*evses: Any, position: Any = (24.9384, 60.1699), **properties: Any) -> dict[str, Any]:
    """`position` is longitude and latitude, as in GeoJSON."""
    defaults = {"id": "L1", "name": "Koekatu", "operator": OPERATOR, "evses": list(evses)}
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": position},
        "properties": defaults | properties,
    }


def energy(price: Any = 0.4, **fields: Any) -> dict[str, Any]:
    return {"type": "ENERGY", "price": price, "vat": 25.5, "stepSize": 1} | fields


def per_hour(kind: str, price: Any, **fields: Any) -> dict[str, Any]:
    return {"type": kind, "price": price, "vat": 25.5, "stepSize": 60} | fields


def element(*components: dict[str, Any], **restrictions: Any) -> dict[str, Any]:
    return {"priceComponents": list(components)} | ({"restrictions": restrictions} if restrictions else {})


def tariff(*elements: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """Marked for ad-hoc payment and without VAT. A field of None is left out."""
    defaults = {
        "countryCode": "FI",
        "partyId": "ABC",
        "id": "T1",
        "currency": "EUR",
        "type": "AD_HOC_PAYMENT",
        "taxIncluded": "NO",
        "elements": list(elements) or [element(energy())],
        "lastUpdated": CHANGED,
    }
    return {name: value for name, value in (defaults | fields).items() if value is not None}


class FinlandTest(unittest.TestCase):
    def files(self, locations: Any, tariffs: Any, **fields: Any) -> tuple[Path, Path]:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        paths = Path(directory.name, "locations.json"), Path(directory.name, "tariffs.json")
        for path, name, content in zip(paths, ("features", "tariffs"), (locations, tariffs), strict=True):
            path.write_text(json.dumps({"modifiedAt": CHANGED, name: content} | fields), encoding="utf-8")
        return paths

    def read(self, locations: Any, tariffs: Any = ()) -> list[ChargingPoint]:
        self.problems: Counter[str] = Counter()
        return list(finland.read_points(*self.files(locations, list(tariffs)), self.problems))

    def point(self, *tariffs: dict[str, Any], connectors: Any = (CONNECTOR,), **fields: Any) -> ChargingPoint:
        """`fields` are those of `location`."""
        [point] = self.read([location(EVSE | {"connectors": list(connectors)}, **fields)], tariffs)
        return point

    def tariff(self, *elements: dict[str, Any], **fields: Any) -> RawTariff:
        [result] = self.point(tariff(*elements, **fields)).tariffs
        return result

    def price(self, *tariffs: dict[str, Any], now: datetime = NOW, **fields: Any) -> Tariff | None:
        return price_of(self.point(*tariffs, **fields), now, {})

    def simple_price(self, *tariffs: dict[str, Any], **fields: Any) -> Decimal | None:
        """The only energy price, None if the price is unknown."""
        found = self.price(*tariffs, **fields)
        if found is None:
            return None
        [energy_price] = found.prices
        return energy_price.price


class PointTest(FinlandTest):
    def test_fields(self):
        self.assertEqual(
            ChargingPoint(
                source="fintraffic",
                country="FI",
                time_zone="Europe/Helsinki",
                latitude=60.1699,
                longitude=24.9384,
                evse_id="FI*ABC*E1",
                operator="Esimerkki",
                party="FI*ABC",
                site_name="Koekatu",
                power_kw=150,
                current=Current.DC,
                updated=datetime(2026, 6, 29, 8, tzinfo=UTC),
            ),
            self.point(connectors=[CONNECTOR | {"tariffIds": None}]),
        )

    def test_no_point_id_is_published(self):
        self.assertIsNone(self.point(tariff()).point_id)

    def test_time_of_the_change_is_that_of_the_price(self):
        self.assertEqual(datetime(2026, 6, 30, 10, tzinfo=UTC), self.point(tariff()).updated)

    def test_tesla_is_recognised_by_code_and_by_name(self):
        for operator in (
            {"partyId": "TSL", "countryCode": "FI", "details": {"name": "Joku"}},
            {"partyId": "XYZ", "countryCode": "FI", "details": {"name": "Tesla"}},
        ):
            with self.subTest(operator):
                point = self.point(operator=operator)
                self.assertEqual([], list(without_tesla([point], Counter())))
        self.assertEqual(1, len(list(without_tesla([self.point()], Counter()))))

    def test_position_outside_finland(self):
        for name, position, is_inside in (
            ("Hanko", (22.97, 59.82), True),
            ("Mariehamn", (19.94, 60.10), True),
            ("Utsjoki", (27.03, 69.91), True),
            ("Ilomantsi", (30.93, 62.67), True),
            ("Tallinn", (24.75, 59.44), False),
            ("Stockholm", (18.07, 59.33), False),
            ("latitude first", (60.17, 24.94), False),
            ("zero", (0, 0), False),
        ):
            with self.subTest(name):
                self.assertEqual(is_inside, bool(self.read([location(EVSE, position=position)], [tariff()])))
                self.assertEqual({} if is_inside else {"point: position not in Finland": 1}, self.problems)

    def test_unreadable_entries_are_left_out(self):
        for name, entry, problem in (
            ("location", 1, "location: unreadable"),
            ("properties", {"type": "Feature"}, "location: unreadable"),
            ("point", location("E1"), "point: unreadable"),
            ("no operator", location(EVSE, operator=None), "point: no operator"),
            ("no code", location(EVSE, operator={"details": {"name": "Joku"}}), "point: no operator"),
            ("no position", location(EVSE) | {"geometry": None}, "point: unreadable position"),
            ("text as position", location(EVSE, position=("a", "b")), "point: unreadable position"),
            ("one coordinate", location(EVSE, position=(24.9,)), "point: unreadable position"),
        ):
            with self.subTest(name):
                self.assertEqual(1, len(self.read([entry, location(EVSE | {"id": "FI*ABC*E2"})], [tariff()])))
                self.assertEqual({problem: 1}, self.problems)

    def test_missing_names(self):
        point = self.point(name=None, operator=OPERATOR | {"details": None})
        self.assertEqual((None, None, "FI*ABC"), (point.operator, point.site_name, point.party))

    def test_the_strongest_connector_counts(self):
        weak = CONNECTOR | {"powerType": "AC_3_PHASE", "maxElectricPower": 22000}
        for connectors, expected in (
            ([weak, CONNECTOR], (150, Current.DC)),
            ([weak], (22, Current.AC)),
            ([weak | {"powerType": "AC_1_PHASE", "maxElectricPower": 3680}], (3.68, Current.AC)),
            ([CONNECTOR | {"maxElectricPower": 0}], (None, Current.DC)),
            ([CONNECTOR | {"maxElectricPower": 150_000_000}], (None, Current.DC)),
            ([CONNECTOR | {"maxElectricPower": None, "powerType": None}], (None, None)),
            ([], (None, None)),
        ):
            with self.subTest(connectors):
                point = self.point(connectors=connectors)
                self.assertEqual(expected, (point.power_kw, point.current))

    def test_the_newer_entry_of_an_evse_id_counts(self):
        old = EVSE | {"modifiedAt": "2026-01-01T00:00:00Z"}
        for entries in ((old, EVSE), (EVSE, old)):
            with self.subTest(entries[0]["modifiedAt"]):
                [point] = self.read([location(e, name=e["modifiedAt"]) for e in entries], [tariff()])
                self.assertEqual(EVSE["modifiedAt"], point.site_name)
                self.assertEqual({"point: EVSE ID occurs twice": 1}, self.problems)


class TaxTest(FinlandTest):
    def test_price_without_vat(self):
        self.assertEqual(Decimal("0.5020"), self.simple_price(tariff(element(energy(0.40)))))

    def test_price_with_vat(self):
        self.assertEqual(Decimal("0.4000"), self.simple_price(tariff(element(energy(0.40)), taxIncluded="YES")))

    def test_no_statement_on_vat(self):
        for stated in ("N/A", None, "", "MAYBE"):
            with self.subTest(stated):
                self.assertIsNone(self.price(tariff(taxIncluded=stated)))

    def test_rate(self):
        for rate, expected in ((None, Decimal("0.5020")), (0, None), (24, None), (Decimal("0.255"), Decimal("0.5020"))):
            with self.subTest(rate):
                price = energy(0.40, vat=None if rate is None else float(rate))
                self.assertEqual(expected, self.simple_price(tariff(element(price))))

    def test_fees_get_vat_as_well(self):
        found = self.price(tariff(element(energy(), {"type": "FLAT", "price": 1, "vat": 25.5, "stepSize": 1})))
        self.assertEqual((Fee(ComponentKind.START, Decimal("1.2550")),), found.fees)


class UseTest(FinlandTest):
    def test_only_tariffs_marked_for_ad_hoc_payment_give_a_price(self):
        for kind, expected in (
            ("AD_HOC_PAYMENT", Decimal("0.5020")),
            ("REGULAR", None),
            ("PROFILE_GREEN", None),
            (None, None),
        ):
            with self.subTest(kind):
                self.assertEqual(expected, self.simple_price(tariff(type=kind)))

    def test_point_without_a_usable_tariff_stays(self):
        point = self.point(tariff(type=None))
        self.assertEqual(((), "Esimerkki"), (point.tariffs, point.operator))
        self.assertEqual({"tariff: not marked for ad-hoc payment": 1}, self.problems)

    def test_tariff_without_a_mark_at_a_listed_operator(self):
        with patch.dict(finland.UNMARKED_TARIFFS_IN_USE, {"FI*ABC": "Equal to the page of the operator."}):
            self.assertEqual(Decimal("0.5020"), self.simple_price(tariff(type=None)))
            self.assertIsNone(self.price(tariff(type="REGULAR")))
        with patch.dict(finland.UNMARKED_TARIFFS_IN_USE, {"NO*ABC": "Another operator."}):
            self.assertIsNone(self.price(tariff(type=None)))

    def test_operator_whose_prices_are_only_for_its_app(self):
        with patch.dict(finland.APP_ONLY, {"FI*ABC": "Its page says so."}):
            point = self.point(tariff())
        self.assertEqual(((), "Esimerkki"), (point.tariffs, point.operator))
        self.assertEqual({"tariff: of an operator whose prices are only for its app": 1}, self.problems)
        self.assertEqual({"NO*AIM"}, set(finland.APP_ONLY))

    def test_operator_that_states_only_the_price_of_the_moment(self):
        with patch.dict(finland.PRICE_OF_THE_MOMENT, {"FI*ABC": "It changes during the day."}):
            point = self.point(tariff())
        self.assertEqual(((), "Esimerkki"), (point.tariffs, point.operator))
        self.assertEqual({"tariff: applies only at the moment of the download": 1}, self.problems)
        self.assertEqual({"FI*NES"}, set(finland.PRICE_OF_THE_MOMENT))

    def test_no_operator_is_listed_yet(self):
        self.assertEqual({}, finland.UNMARKED_TARIFFS_IN_USE)

    def test_marked_tariff_beside_others(self):
        both = [CONNECTOR | {"tariffIds": ["T1", "T2"]}]
        for kind in (None, "REGULAR"):
            with self.subTest(kind):
                other = tariff(element(energy(0.2)), id="T2", type=kind)
                self.assertEqual(Decimal("0.5020"), self.simple_price(tariff(), other, connectors=both))

    def test_contradicting_marked_tariffs(self):
        both = [CONNECTOR | {"tariffIds": ["T1", "T2"]}]
        self.assertIsNone(self.price(tariff(), tariff(element(energy(0.2)), id="T2"), connectors=both))

    def test_tariff_that_is_not_published(self):
        self.assertIsNone(self.price())
        self.assertEqual({"tariff: ID not in the file": 1}, self.problems)
        # It has no mark for ad-hoc payment, so the one that has it applies.
        both = [CONNECTOR | {"tariffIds": ["T1", "T9"]}]
        self.assertEqual(Decimal("0.5020"), self.simple_price(tariff(), connectors=both))

    def test_tariff_of_another_operator_with_the_same_id(self):
        self.assertIsNone(self.price(tariff(partyId="XYZ")))
        self.assertIsNone(self.price(tariff(countryCode="NO")))

    def test_connectors_with_different_tariffs(self):
        other = tariff(element(energy(0.2)), id="T2")
        connectors = [CONNECTOR, CONNECTOR | {"tariffIds": ["T2"]}]
        self.assertIsNone(self.price(tariff(), other, connectors=connectors))
        self.assertEqual({"tariff: differs between the connectors of a point": 1}, self.problems)
        self.assertIsNone(self.price(tariff(), connectors=[CONNECTOR, CONNECTOR | {"tariffIds": None}]))


class MixedUpTest(FinlandTest):
    AC, DC = tariff(element(energy(0.2)), id="AC"), tariff(element(energy(0.3)), id="DC")

    def prices(self, *chargers: tuple[str, str], tariffs: Any = (AC, DC), listed: bool = True) -> list[str | None]:
        """The price of each charger, which is given by its current and the ID of its tariff."""
        evses = [
            EVSE
            | {
                "id": f"FI*ABC*E{number}",
                "connectors": [
                    CONNECTOR
                    | {"powerType": "DC" if current == "DC" else "AC_3_PHASE", "tariffIds": [tariff_id]}
                ],
            }
            for number, (current, tariff_id) in enumerate(chargers)
        ]
        with patch.dict(finland.ONE_PRICE_PER_CURRENT, {"FI*ABC": "Reason."} if listed else {}):
            points = self.read([location(*evses)], tariffs)
        found = [price_of(point, NOW, {}) for point in points]
        return [None if f is None else str(f.prices[0].price) for f in found]

    def test_tariff_of_the_other_current_gives_no_price(self):
        usual = [("AC", "AC")] * 3 + [("DC", "DC")] * 3
        self.assertEqual(
            ["0.2510"] * 3 + ["0.3765"] * 3 + [None, None], self.prices(*usual, ("AC", "DC"), ("DC", "AC"))
        )
        self.assertEqual({"tariff: that of the other current": 2}, self.problems)

    def test_other_operators_can_have_any_tariff(self):
        usual = [("AC", "AC")] * 2 + [("DC", "DC")] * 2
        self.assertEqual("0.2510", self.prices(*usual, ("DC", "AC"), listed=False)[-1])

    def test_one_tariff_for_both_currents(self):
        self.assertEqual(["0.2510"] * 3, self.prices(("AC", "AC"), ("AC", "AC"), ("DC", "AC")))

    def test_a_third_tariff_is_used(self):
        third = tariff(element(energy(0.4)), id="X")
        chargers = [("AC", "AC")] * 2 + [("DC", "DC")] * 2 + [("DC", "X")]
        self.assertEqual("0.5020", self.prices(*chargers, tariffs=(self.AC, self.DC, third))[-1])

    def test_listed_operators(self):
        self.assertEqual({"FI*LDL"}, set(finland.ONE_PRICE_PER_CURRENT))


class TariffTest(FinlandTest):
    def test_names_of_the_fields_are_read_as_those_of_ocpi(self):
        self.assertEqual(
            RawTariff(
                currency="EUR",
                components=(
                    PriceComponent(
                        ComponentKind.CHARGING,
                        Decimal("0.2"),
                        Decimal("25.5"),
                        Conditions(
                            days=frozenset({0, 6}),
                            start=time(7),
                            end=time(21),
                            valid_from=date(2026, 1, 1),
                            valid_until=date(2027, 1, 1),
                            from_minute=45,
                            until_minute=90,
                            min_power=Decimal(50),
                            max_power=Decimal(105),
                        ),
                        step_seconds=900,
                    ),
                ),
                tax=Tax.NET,
                use=TariffUse.AD_HOC,
                valid_from=datetime(2026, 1, 1, tzinfo=UTC),
                valid_until=datetime(2027, 1, 1, tzinfo=UTC),
            ),
            self.tariff(
                element(
                    per_hour("TIME", 12, stepSize=900),
                    dayOfWeek=["MONDAY", "SUNDAY"],
                    startTime="07:00",
                    endTime="21:00",
                    startDate="2026-01-01",
                    endDate="2027-01-01",
                    minDuration=2700,
                    maxDuration=5400,
                    minPower=50,
                    maxPower=105,
                ),
                startDateTime="2026-01-01T00:00:00Z",
                endDateTime="2027-01-01T00:00:00Z",
            ),
        )

    def test_prices_by_time_of_day(self):
        found = self.price(
            tariff(
                element(energy(0.38), startTime="07:00", endTime="21:00"),
                element(energy(0.32), startTime="21:00", endTime="07:00"),
                taxIncluded="YES",
            )
        )
        self.assertEqual(
            {
                EnergyPrice(Decimal("0.3200"), Window(start=0, end=420)),
                EnergyPrice(Decimal("0.3800"), Window(start=420, end=1260)),
                EnergyPrice(Decimal("0.3200"), Window(start=1260, end=1440)),
            },
            set(found.prices),
        )

    def test_prices_by_day_of_the_week(self):
        found = self.price(
            tariff(
                element(energy(0.30), dayOfWeek=["SATURDAY", "SUNDAY"]),
                element(energy(0.40), dayOfWeek=["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY"]),
                taxIncluded="YES",
            )
        )
        self.assertEqual(
            {EnergyPrice(Decimal("0.3000"), Window(days=96)), EnergyPrice(Decimal("0.4000"), Window(days=31))},
            set(found.prices),
        )

    def test_dates_are_days_in_finland(self):
        ending = tariff(
            element(energy(0.40), endDate="2026-07-02"),
            element(energy(0.50), startDate="2026-07-02"),
            taxIncluded="YES",
        )
        midnight = datetime(2026, 7, 1, 21, tzinfo=UTC)
        self.assertEqual(
            (
                EnergyPrice(Decimal("0.4000"), Window(valid_until=midnight)),
                EnergyPrice(Decimal("0.5000"), Window(valid_from=midnight)),
            ),
            self.price(ending).prices,
        )

    def test_fee_after_some_time(self):
        """Once as a fee of its own, and once beside an energy price that is stated for both parts of the session."""
        fees = per_hour("TIME", 12), per_hour("PARKING_TIME", 12)
        for name, elements in (
            ("separate", (element(energy()), element(*fees, minDuration=2700))),
            ("in parts", (element(energy(), maxDuration=2700), element(energy(), *fees, minDuration=2700))),
        ):
            with self.subTest(name):
                found = self.price(tariff(*elements, taxIncluded="YES"))
                self.assertEqual((EnergyPrice(Decimal("0.4000")),), found.prices)
                self.assertEqual((Fee(ComponentKind.MINUTE, Decimal("0.2000"), 45),), found.fees)

    def test_price_that_depends_on_the_power_while_charging(self):
        self.assertIsNone(
            self.price(tariff(element(energy(0.3), maxPower=50), element(energy(0.4), minPower=50)))
        )

    def test_minimum_price(self):
        stated = tariff(minPrice={"beforeTaxes": 0.5, "afterTaxes": 0.6275})
        self.assertEqual((Fee(ComponentKind.MINIMUM, Decimal("0.6275")),), self.price(stated).fees)

    def test_terms_that_cannot_be_published_make_the_price_unknown(self):
        for name, elements in (
            ("unknown kind", [element(energy(), per_hour("CONGESTION_TIME", 6))]),
            ("unknown condition", [element(energy(), maxKwh=20)]),
            ("large step", [element(energy(stepSize=5000))]),
            ("only per hour", [element(per_hour("TIME", 12))]),
            ("free", [element(energy(0))]),
            ("no number", [element(energy("a"))]),
        ):
            with self.subTest(name):
                self.assertIsNone(self.price(tariff(*elements)))

    def test_price_of_a_reservation_is_ignored(self):
        reservation = element(per_hour("TIME", 6), reservation="RESERVATION")
        found = self.price(tariff(reservation, element(energy())))
        self.assertEqual(((EnergyPrice(Decimal("0.5020")),), ()), (found.prices, found.fees))

    def test_unreadable_tariff_makes_the_price_unknown(self):
        for name, broken in (
            ("no elements", tariff() | {"elements": None}),
            ("element", tariff(1)),
            ("validity", tariff(endDateTime="soon")),
        ):
            with self.subTest(name):
                self.assertIsNone(self.price(broken))
                self.assertEqual({"tariff: unreadable": 1}, self.problems)

    def test_tariff_without_id_is_counted(self):
        self.assertIsNone(self.price(tariff(id=None)))
        self.assertEqual(1, self.problems["tariff: no ID"])

    def test_tariff_that_has_ended(self):
        self.assertIsNone(self.price(tariff(endDateTime="2026-07-01T11:00:00Z")))


class FilesTest(FinlandTest):
    def test_both_files_are_asked_for_compressed(self):
        with patch.object(finland, "download") as download:
            paths = finland.download_files(Path("work"))
        self.assertEqual((Path("work/locations.json"), Path("work/tariffs.json")), paths)
        self.assertEqual(
            [
                call(finland.LOCATIONS_URL, paths[0], compressed=True),
                call(finland.TARIFFS_URL, paths[1], compressed=True),
            ],
            download.call_args_list,
        )

    def test_a_file_with_another_content_is_an_error(self):
        locations, tariffs = self.files([], [])
        for paths in ((tariffs, tariffs), (locations, locations)):
            with self.subTest(paths[0].name), self.assertRaises(ValueError):
                list(finland.read_points(*paths, Counter()))
        locations.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            list(finland.read_points(locations, tariffs, Counter()))

    def test_data_time_is_the_older_one(self):
        locations, tariffs = self.files([], [])
        self.assertEqual(datetime(2026, 6, 30, 10, tzinfo=UTC), finland.data_time(locations, tariffs))
        tariffs.write_text('{"modifiedAt": "2026-06-30T09:00:00Z", "tariffs": []}', encoding="utf-8")
        self.assertEqual(datetime(2026, 6, 30, 9, tzinfo=UTC), finland.data_time(locations, tariffs))

    def test_missing_data_time_is_an_error(self):
        with self.assertRaises(ValueError):
            finland.data_time(*self.files([], [], modifiedAt=None))


if __name__ == "__main__":
    unittest.main()
