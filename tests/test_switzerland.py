import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

from ev_price_data.model import ChargingPoint, ComponentKind, Current, RawTariff, Tariff, TariffUse, Tax
from ev_price_data.prices import price_of
from ev_price_data.sources import switzerland
from ev_price_data.sources.switzerland import download_files, read_points

NOW = datetime(2026, 7, 1, 12, tzinfo=UTC)
UNITS_PER_EURO = {"CHF": Decimal("0.93")}
CHANGED = "2026-06-30T10:00:00Z"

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
    "uid": "CH*ABC*E1",
    "evse_id": "CH*ABC*E1",
    "status": "AVAILABLE",
    "connectors": [CONNECTOR],
    "last_updated": CHANGED,
}
LOCATION = {
    "country_code": "CH",
    "party_id": "ABC",
    "id": "L1",
    "publish": True,
    "name": "Testplatz",
    "country": "CHE",
    "time_zone": "Europe/Berlin",
    "coordinates": {"latitude": "46.9480", "longitude": "7.4470"},
    "operator": {"name": "Beispiel"},
    "evses": [EVSE],
}


def energy(price: Any = 0.5, **fields: Any) -> dict[str, Any]:
    return {"type": "ENERGY", "price": price, "vat": 8.1, "step_size": 1, **fields}


def per_hour(kind: str, price: Any) -> dict[str, Any]:
    return {"type": kind, "price": price, "vat": 8.1, "step_size": 60}


def element(*components: dict[str, Any], **restrictions: Any) -> dict[str, Any]:
    return {"price_components": list(components), "restrictions": restrictions}


def tariff(*elements: dict[str, Any], **fields: Any) -> dict[str, Any]:
    defaults = {
        "country_code": "CH",
        "party_id": "ABC",
        "id": "T1",
        "currency": "CHF",
        "tax_included": "YES",
        "last_updated": CHANGED,
    }
    return defaults | {"elements": list(elements or [element(energy())])} | fields


def response(data: list[Any]) -> str:
    return json.dumps({"data": data, "status_code": 1000})


class SwitzerlandTest(unittest.TestCase):
    def read(self, *location_pages: list[Any], tariffs: list[Any]) -> list[ChargingPoint]:
        self.problems: Counter[str] = Counter()
        with tempfile.TemporaryDirectory() as directory:
            locations = []
            for number, page in enumerate(location_pages):
                locations.append(Path(directory, f"locations-{number}.json"))
                locations[-1].write_text(response(page), encoding="utf-8")
            tariff_page = Path(directory, "tariffs.json")
            tariff_page.write_text(response(tariffs), encoding="utf-8")
            return list(read_points(locations, [tariff_page], self.problems))

    def point(self, *tariffs: dict[str, Any], connectors: Any = (CONNECTOR,), **fields: Any) -> ChargingPoint:
        """`fields` are those of the location."""
        location = LOCATION | {"evses": [EVSE | {"connectors": list(connectors)}]} | fields
        [point] = self.read([location], tariffs=list(tariffs))
        return point

    def tariff(self, *elements: dict[str, Any], **fields: Any) -> RawTariff:
        [result] = self.point(tariff(*elements, **fields)).tariffs
        return result

    def price(self, point: ChargingPoint) -> Tariff | None:
        return price_of(point, NOW, UNITS_PER_EURO)

    def test_point(self) -> None:
        point = self.point(tariff())
        self.assertEqual(
            (point.source_key, point.country, point.time_zone, point.point_id, point.party),
            ("sfoe", "CH", "Europe/Zurich", "CH/ABC/L1/CH*ABC*E1", "CH*ABC"),
        )
        self.assertEqual((point.operator, point.site_name, point.evse_id), ("Beispiel", "Testplatz", "CH*ABC*E1"))
        self.assertEqual((point.power_kw, point.current), (150.0, Current.DC))
        self.assertEqual(point.updated, datetime(2026, 6, 30, 10, tzinfo=UTC))

    def test_country_follows_from_the_position(self) -> None:
        point = self.point(tariff(), coordinates={"latitude": "47.1410", "longitude": "9.5215"})
        self.assertEqual((point.country, point.time_zone), ("LI", "Europe/Vaduz"))
        # Gland, on the shore of Lake Geneva, and Trübbach, across the Rhine from Liechtenstein.
        for latitude, longitude in (("46.4146", "6.2734"), ("47.0752", "9.4860")):
            point = self.point(tariff(), coordinates={"latitude": latitude, "longitude": longitude})
            self.assertEqual(point.country, "CH")

    def test_points_abroad_are_skipped_and_counted(self) -> None:
        location = LOCATION | {"coordinates": {"latitude": "48.1582", "longitude": "11.5786"}}
        self.assertEqual(self.read([location], tariffs=[]), [])
        self.assertEqual(self.problems["point: position not in Switzerland or Liechtenstein"], 1)

    def test_unusable_points_are_counted_by_reason(self) -> None:
        cases = {
            "point: removed or planned": {"evses": [EVSE | {"status": "REMOVED"}]},
            "point: not for publication": {"publish": False},
            "point: unreadable position": {"coordinates": {"latitude": "x", "longitude": "7"}},
            "point: no ID": {"evses": [EVSE | {"uid": ""}]},
            "point: unreadable": {"evses": ["x"]},
            "location: unreadable": {"evses": "x"},
        }
        for reason, fields in cases.items():
            with self.subTest(reason):
                self.assertEqual(self.read([LOCATION | fields], tariffs=[]), [])
                self.assertEqual(self.problems[reason], 1)

    def test_location_on_two_pages_is_read_once(self) -> None:
        self.assertEqual(len(self.read([LOCATION], [LOCATION], tariffs=[])), 1)
        self.assertEqual(self.problems["location: listed twice"], 1)

    def test_newest_of_two_entries_with_the_same_evse_id(self) -> None:
        older = LOCATION | {"id": "L2", "evses": [EVSE | {"last_updated": "2025-01-01T00:00:00Z"}]}
        [point] = self.read([LOCATION, older], tariffs=[])
        self.assertEqual(point.point_id, "CH/ABC/L1/CH*ABC*E1")
        self.assertEqual(self.problems["point: EVSE ID occurs twice"], 1)

    def test_tax_included(self) -> None:
        cases = (
            ("YES", 8.1, Tax.GROSS),
            ("NO", 8.1, Tax.NET),
            ("N/A", None, Tax.GROSS),
            ("N/A", 8.1, Tax.UNSTATED),
            (None, 8.1, Tax.UNSTATED),
        )
        for included, vat, expected in cases:
            with self.subTest(included=included, vat=vat):
                result = self.tariff(element(energy(vat=vat)), tax_included=included)
                self.assertEqual(result.components[0].tax, expected)

    def test_operators_read_differently(self) -> None:
        for party, included, expected in (("073", "NO", Tax.GROSS), ("ELC", "N/A", Tax.NET)):
            with self.subTest(party):
                raw = tariff(party_id=party, tax_included=included)
                [result] = self.point(raw, party_id=party).tariffs
                self.assertEqual(result.components[0].tax, expected)

    def test_net_price_gets_vat_added(self) -> None:
        price = self.price(self.point(tariff(tax_included="NO")))
        assert price is not None
        self.assertEqual((price.currency, price.prices[0].price), ("CHF", Decimal("0.5405")))

    def test_currency_is_kept(self) -> None:
        price = self.price(self.point(tariff(currency="EUR")))
        assert price is not None
        self.assertEqual((price.currency, price.prices[0].price), ("EUR", Decimal("0.5")))

    def test_components_keep_their_order_and_kinds(self) -> None:
        result = self.tariff(
            element(per_hour("TIME", 6), per_hour("PARKING_TIME", 12)),
            element(energy(), {"type": "FLAT", "price": 1, "vat": 8.1}),
        )
        self.assertEqual(
            [(c.kind, c.price) for c in result.components],
            [
                (ComponentKind.CHARGING, Decimal("0.1")),
                (ComponentKind.IDLE, Decimal("0.2")),
                (ComponentKind.ENERGY, Decimal("0.5")),
                (ComponentKind.START, Decimal(1)),
            ],
        )

    def test_restrictions(self) -> None:
        result = self.tariff(element(energy(), start_time="06:00", min_kwh=1, min_duration=3600))
        conditions = result.components[0].conditions
        self.assertEqual((conditions.start, conditions.from_minute, conditions.other), (time(6), 60, {"min_kwh"}))

    def test_reservation_is_left_out(self) -> None:
        result = self.tariff(element(energy(9), reservation="RESERVATION"), element(energy()))
        self.assertEqual([c.price for c in result.components], [Decimal("0.5")])

    def test_unreadable_price(self) -> None:
        self.assertIsNone(self.tariff(element(energy("x"))).components[0].price)

    def test_minimum_price(self) -> None:
        result = self.tariff(element(energy()), min_price={"before_taxes": 27.75, "after_taxes": 30})
        minimum = result.components[-1]
        self.assertEqual((minimum.kind, minimum.price, minimum.tax), (ComponentKind.MINIMUM, 30, Tax.GROSS))

    def test_terms_without_a_field(self) -> None:
        result = self.tariff(element(energy(step_size=5000), {"type": "OTHER", "price": 1}))
        self.assertEqual(result.unsupported, {"step_size of ENERGY", "OTHER"})

    def test_use_and_validity(self) -> None:
        result = self.tariff(
            type="AD_HOC_PAYMENT", start_date_time="2026-01-01T00:00:00Z", end_date_time="2027-01-01T00:00:00"
        )
        self.assertEqual(result.use, TariffUse.AD_HOC)
        self.assertEqual(result.valid_until, datetime(2027, 1, 1, tzinfo=UTC))

    def test_regular_tariff_alone_gives_no_price(self) -> None:
        self.assertIsNone(self.price(self.point(tariff(type="REGULAR"))))

    def test_fastned_regular_tariff_and_liechtenstein_vat(self) -> None:
        fastned = tariff(element(energy(0.6938)), party_id="FAS", type="REGULAR", tax_included="NO")
        price = self.price(
            self.point(fastned, party_id="FAS", coordinates={"latitude": "47.1410", "longitude": "9.5215"})
        )
        assert price is not None
        self.assertEqual((price.currency, price.prices[0].price), ("CHF", Decimal("0.7500")))

    def test_unreadable_tariff_makes_the_price_unknown(self) -> None:
        point = self.point(tariff(start_date_time="soon"))
        self.assertIsNone(self.price(point))
        self.assertEqual(self.problems["tariff: unreadable"], 1)

    def test_tariff_is_found_only_within_its_party(self) -> None:
        point = self.point(tariff(party_id="XYZ"))
        self.assertIsNone(self.price(point))
        self.assertEqual(self.problems["tariff: ID not in the list"], 1)

    def test_connectors_with_different_tariffs(self) -> None:
        other = CONNECTOR | {"id": "2", "tariff_ids": ["T2"]}
        second = tariff(element(energy(0.7)), id="T2")
        point = self.point(tariff(), second, connectors=(CONNECTOR, other))
        self.assertIsNone(self.price(point))
        self.assertEqual(self.problems["tariff: differs between the connectors of a point"], 1)

    def test_download_reads_pages_until_one_is_empty(self) -> None:
        requested: list[str] = []
        # A page can be shorter than asked for without being the last one.
        pages = {"locations": [[1, 2], [3], []], "tariffs": [[1], []]}

        def fake_download(url: str, target: Path) -> None:
            requested.append(url.removeprefix(switzerland.BASE_URL))
            module = target.name.split("-")[0]
            target.write_text(response(pages[module].pop(0)), encoding="utf-8")

        with tempfile.TemporaryDirectory() as directory, patch.object(switzerland, "download", fake_download):
            locations, tariffs = download_files(Path(directory))
        self.assertEqual((len(locations), len(tariffs)), (2, 1))
        self.assertEqual(
            requested,
            [
                "/locations?limit=1000&offset=0",
                "/locations?limit=1000&offset=2",
                "/locations?limit=1000&offset=3",
                "/tariffs?limit=1000&offset=0",
                "/tariffs?limit=1000&offset=1",
            ],
        )


if __name__ == "__main__":
    unittest.main()
