import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ev_price_data import ocpi
from ev_price_data.download import DownloadError
from ev_price_data.model import ChargingPoint, ComponentKind, Current, Fee, PriceComponent, Tariff, Tax
from ev_price_data.prices import price_of
from ev_price_data.sources import vialietuva

NOW = datetime(2026, 7, 1, 12, tzinfo=UTC)
NOW_AFTER = datetime(2026, 7, 2, 12, tzinfo=UTC)
CHANGED = "2026-06-30T13:00:00"
VILNIUS = ZoneInfo("Europe/Vilnius")

CONNECTOR = {"power_type": "DC", "max_electric_power": 150000, "tariff_ids": ["T1"], "last_updated": CHANGED}
EVSE = {"evse_id": "LT*ELD*E1", "status": "AVAILABLE", "connectors": [CONNECTOR], "last_updated": CHANGED}


def location(*evses: Any, party: str = "ELD", position: Any = ("54.6872", "25.2797"), **fields: Any) -> dict[str, Any]:
    """`position` is latitude and longitude."""
    return {
        "country_code": "LT",
        "party_id": party,
        "name": "Gatve",
        "operator": {"name": "Pavyzdys"},
        "coordinates": {"latitude": position[0], "longitude": position[1]},
        "evses": list(evses),
        "last_updated": CHANGED,
    } | fields


def energy(price: Any = "0.4000", **fields: Any) -> dict[str, Any]:
    return {"type": "ENERGY", "price": price, "vat": None, "step_size": 1} | fields


def element(*components: dict[str, Any], **restrictions: Any) -> dict[str, Any]:
    return {"price_components": list(components), "restrictions": restrictions or None}


def tariff(*elements: dict[str, Any], party: str = "ELD", **fields: Any) -> dict[str, Any]:
    return {
        "country_code": "LT",
        "party_id": party,
        "id": "T1",
        "currency": "EUR",
        "min_price": None,
        "elements": list(elements) or [element(energy())],
        "tax_included": None,
        "end_date_time": None,
        "last_updated": "2026-02-24 16:50:08",
    } | fields


def envelope(data: Any, **fields: Any) -> str:
    return json.dumps({"status_code": 1000, "data": data} | fields)


class VialietuvaTest(unittest.TestCase):
    def directory(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def files(self, pages: list[list[Any]], tariffs: list[Any]) -> tuple[list[Path], Path]:
        directory = self.directory()
        paths = [directory / f"locations-{number}.json" for number in range(len(pages))]
        for path, data in zip([*paths, directory / "tariffs.json"], [*pages, tariffs], strict=True):
            path.write_text(envelope(data), encoding="utf-8")
        return paths, directory / "tariffs.json"

    def read(self, locations: list[Any], tariffs: list[Any] | None = None) -> list[ChargingPoint]:
        self.problems: Counter[str] = Counter()
        tariffs = [tariff()] if tariffs is None else tariffs
        return list(vialietuva.read_points(*self.files([locations], tariffs), self.problems))

    def point(self, *tariffs: dict[str, Any], connector: dict[str, Any] = CONNECTOR, **fields: Any) -> ChargingPoint:
        [point] = self.read([location(EVSE | {"connectors": [connector]}, **fields)], list(tariffs))
        return point

    def price(self, *tariffs: dict[str, Any], **fields: Any) -> Tariff | None:
        return price_of(self.point(*tariffs, **fields), NOW, {})

    def simple_price(self, *tariffs: dict[str, Any], **fields: Any) -> Decimal | None:
        """The only energy price, None if the price is unknown."""
        found = self.price(*tariffs, **fields)
        if found is None:
            return None
        [energy_price] = found.prices
        return energy_price.price


class DownloadTest(VialietuvaTest):
    def download(self, pages: list[Any], totals: list[str | None]) -> tuple[list[Path], Path]:
        """`pages` holds per request of locations its entries or the error that it raises."""
        self.requests: list[str] = []
        answers = list(zip(pages, totals, strict=True))

        def fake(url: str, target: Path, **options: Any) -> Message:
            self.assertEqual({"user_agent": "ev-price-data/1.0", "compressed": True}, options)
            self.requests.append(url)
            headers = Message()
            if url == vialietuva.TARIFFS_URL:
                target.write_text(envelope([tariff()]), encoding="utf-8")
                return headers
            content, total = answers.pop(0)
            if isinstance(content, Exception):
                raise content
            target.write_text(envelope(content), encoding="utf-8")
            if total is not None:
                headers["x-total-count"] = total
            return headers

        with patch.object(vialietuva, "download", fake):
            return vialietuva.download_files(self.directory())

    def urls(self, *offsets: int) -> list[str]:
        return [f"{vialietuva.LOCATIONS_URL}?offset={offset}&limit=1000" for offset in offsets]

    def test_short_and_empty_pages_are_read_up_to_the_total(self):
        entries = [[location(EVSE)], [], [location(EVSE | {"evse_id": "LT*ELD*E2"})]]
        pages, tariffs = self.download(entries, ["2001"] * 3)
        self.assertEqual([*self.urls(0, 1000, 2000), vialietuva.TARIFFS_URL], self.requests)
        self.assertEqual(2, len(list(vialietuva.read_points(pages, tariffs, Counter()))))

    def test_no_request_beyond_the_total(self):
        for total, offsets in (("1", (0,)), ("1000", (0,)), ("1001", (0, 1000))):
            with self.subTest(total):
                self.download([[]] * len(offsets), [total] * len(offsets))
                self.assertEqual([*self.urls(*offsets), vialietuva.TARIFFS_URL], self.requests)

    def test_missing_page(self):
        with self.assertRaises(DownloadError):
            self.download([[location(EVSE)], DownloadError("status 404", 404)], ["1500", None])

    def test_missing_or_unusable_total(self):
        for total in (None, "", "many", "0", "-1", "1000000000"):
            with self.subTest(total), self.assertRaisesRegex(ValueError, "X-Total-Count"):
                self.download([[]], [total])
        with self.assertRaisesRegex(ValueError, "X-Total-Count"):
            self.download([[], []], ["1500", None])

    def test_page_without_data(self):
        for content in ('{"data": null}', "[]", '{"status_code": 2000, "data": []}', ""):
            with self.subTest(content):
                pages, tariffs = self.files([[]], [])
                pages[0].write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    list(vialietuva.read_points(pages, tariffs, Counter()))


class PointTest(VialietuvaTest):
    def test_fields(self):
        self.assertEqual(
            ChargingPoint(
                source="vialietuva",
                country="LT",
                time_zone="Europe/Vilnius",
                latitude=54.6872,
                longitude=25.2797,
                evse_id="LT*ELD*E1",
                operator="Pavyzdys",
                party="LT*ELD",
                site_name="Gatve",
                power_kw=150,
                current=Current.DC,
                updated=datetime(2026, 6, 30, 10, tzinfo=UTC),
            ),
            self.point(connector=CONNECTOR | {"tariff_ids": []}),
        )

    def test_points_of_all_pages(self):
        pages = [[location(EVSE)], [], [location(EVSE | {"evse_id": "LT*ELD*E2"})]]
        self.assertEqual(2, len(list(vialietuva.read_points(*self.files(pages, [tariff()]), Counter()))))

    def test_position_outside_lithuania(self):
        for name, position, is_inside in (
            ("Klaipeda", ("55.70", "21.14"), True),
            ("Riga", ("56.95", "24.11"), False),
            ("longitude first", ("25.28", "54.69"), False),
            ("no number", ("x", "y"), False),
        ):
            with self.subTest(name):
                self.assertEqual(is_inside, bool(self.read([location(EVSE, position=position)])))

    def test_removed_and_planned_points_are_left_out(self):
        for status in ("REMOVED", "PLANNED"):
            with self.subTest(status):
                self.assertEqual([], self.read([location(EVSE | {"status": status})]))
                self.assertEqual({"point: removed or planned": 1}, self.problems)

    def test_the_newest_entry_of_an_evse_id_counts(self):
        old = EVSE | {"last_updated": "2026-01-01 00:00:00"}
        for entries in ((old, EVSE), (EVSE, old)):
            with self.subTest(entries[0]["last_updated"]):
                [point] = self.read([location(e, name=e["last_updated"]) for e in entries])
                self.assertEqual(CHANGED, point.site_name)
        for entries in ((old, EVSE | {"status": "REMOVED"}), (EVSE | {"status": "REMOVED"}, old)):
            self.assertEqual([], self.read([location(e) for e in entries]))

    def test_unreadable_entries(self):
        for entry, problem in (
            (1, "location: unreadable"),
            (location("E1"), "point: unreadable"),
            (location(EVSE, party=""), "point: no operator"),
            (location(EVSE, coordinates=None), "point: unreadable position"),
        ):
            with self.subTest(problem):
                self.assertEqual(1, len(self.read([entry, location(EVSE | {"evse_id": "LT*ELD*E2"})])))
                self.assertEqual({problem: 1}, self.problems)


class DataTimeTest(VialietuvaTest):
    def test_newest_change_of_any_entry(self):
        newest = "2026-07-02 03:00:00"
        expected = datetime(2026, 7, 2, 0, tzinfo=UTC)
        later = {"last_updated": newest}
        for name, pages, tariffs in (
            ("tariff", [[location(EVSE)]], [tariff(**later)]),
            ("location", [[location(EVSE)], [location(**later)]], []),
            ("EVSE", [[location(EVSE | later)]], []),
            ("connector", [[location(EVSE | {"connectors": [CONNECTOR | later]})]], []),
        ):
            with self.subTest(name):
                self.assertEqual(expected, vialietuva.data_time(*self.files(pages, tariffs), NOW_AFTER))

    def test_no_time_at_all(self):
        with self.assertRaises(ValueError):
            vialietuva.data_time(*self.files([[]], []), NOW_AFTER)

    def test_dates_in_the_future_do_not_count(self):
        ahead = location(last_updated="2031-01-03T14:17:53")
        files = self.files([[location(EVSE), ahead]], [])
        self.assertEqual(datetime(2026, 6, 30, 10, tzinfo=UTC), vialietuva.data_time(*files, NOW))
        with self.assertRaises(ValueError):
            vialietuva.data_time(*self.files([[ahead]], []), NOW)


class LocalTimeTest(VialietuvaTest):
    def test_both_formats_in_summer_and_winter(self):
        for text, expected in (
            ("2026-07-15T12:30:00", datetime(2026, 7, 15, 9, 30, tzinfo=UTC)),
            ("2026-07-15 12:30:00", datetime(2026, 7, 15, 9, 30, tzinfo=UTC)),
            ("2026-01-15T12:30:00", datetime(2026, 1, 15, 10, 30, tzinfo=UTC)),
            ("2026-01-15 12:30:00", datetime(2026, 1, 15, 10, 30, tzinfo=UTC)),
            ("2026-01-15T12:30:00Z", datetime(2026, 1, 15, 12, 30, tzinfo=UTC)),
        ):
            with self.subTest(text):
                self.assertEqual(expected, ocpi.local_moment(text, VILNIUS))
                [dated] = self.read([location(EVSE | {"last_updated": text})], [])
                self.assertEqual(expected, dated.updated)

    def test_unreadable_time(self):
        for text in (None, "", "yesterday", 5, "0001-01-01T00:00:00"):
            with self.subTest(text):
                self.assertIsNone(ocpi.local_moment(text, VILNIUS))


class PriceTest(VialietuvaTest):
    def test_amounts_without_a_label_or_labelled_net_are_read_as_net(self):
        for stated in (None, "NO"):
            with self.subTest(stated):
                self.assertEqual(Decimal("0.4840"), self.simple_price(tariff(tax_included=stated)))

    def test_amounts_labelled_gross_give_no_price(self):
        self.assertIsNone(self.price(tariff(tax_included="YES")))

    def test_operator_that_is_not_listed(self):
        self.assertIsNone(self.price(tariff(party="E85"), party="E85"))
        self.assertEqual({"tariff: operator not on the list": 1}, self.problems)

    def test_tariff_id_that_is_not_in_the_file(self):
        self.assertIsNone(self.price())

    def test_tariff_id_that_occurs_twice(self):
        for other in ("ELD", "441"):
            with self.subTest(other):
                self.assertIsNone(self.price(tariff(), tariff(party=other)))
                self.assertEqual(1, self.problems["tariff: ID occurs twice"])
                self.assertEqual(1, self.problems["tariff: ID not in the file or not unique"])

    def test_tariff_ids_that_are_no_list(self):
        self.assertIsNone(self.price(tariff(), connector=CONNECTOR | {"tariff_ids": "T1"}))

    def test_tariff_in_another_currency(self):
        self.assertIsNone(self.price(tariff(element(energy("2.0000")), currency="RON")))
        self.assertEqual(1, self.problems["tariff: not in euros"])

    def test_unreadable_tariff(self):
        for name, fields in (("no elements", {"elements": None}), ("validity", {"end_date_time": "soon"})):
            with self.subTest(name):
                self.assertIsNone(self.price(tariff(**fields)))
                self.assertEqual(1, self.problems["tariff: unreadable"])

    def test_zero_price_for_energy(self):
        self.assertIsNone(self.price(tariff(element(energy("0.0000")))))

    def test_energy_billed_from_a_minimum_amount(self):
        self.assertIsNone(self.price(tariff(element(energy(), min_kwh="1.0000"))))

    def test_validity_is_local_time(self):
        [used] = self.point(tariff(end_date_time="2027-01-01 00:00:00")).tariffs
        self.assertEqual(datetime(2026, 12, 31, 22, tzinfo=UTC), used.valid_until)

    def test_minimum_price_is_read_like_the_tariff(self):
        for stated in (None, "NO"):
            for minimum in ("0.5000", 0.5):
                with self.subTest((stated, minimum)):
                    found = self.price(tariff(min_price=minimum, tax_included=stated))
                    self.assertEqual((Fee(ComponentKind.MINIMUM, Decimal("0.6050")),), found.fees)

    def test_minimum_price_component(self):
        self.assertEqual(PriceComponent(ComponentKind.MINIMUM, Decimal("0.5")), ocpi.minimum_amount("0.5"))
        self.assertIsNone(ocpi.minimum_amount({"excl_vat": 1}).price)
        self.assertEqual(Tax.NET, self.point(tariff(min_price=1)).tariffs[0].tax)

    def test_unreadable_minimum_price(self):
        for minimum in ("free", -1, {"excl_vat": 1}):
            with self.subTest(minimum):
                self.assertIsNone(self.price(tariff(min_price=minimum)))


class IgnitisTest(VialietuvaTest):
    BLOCKING = element({"type": "PARKING_TIME", "price": "4.9600", "step_size": 60}, min_duration=900)
    OWN = tariff(element(energy("0.3900")), BLOCKING, party="IGN", id="OWN", tax_included="NO")
    OTHER = tariff(element(energy("0.3900")), party="441", id="OTHER")

    def ignitis(self, *ids: str, power: int = 150000) -> Decimal | None:
        connector = CONNECTOR | {"tariff_ids": list(ids), "max_electric_power": power}
        return self.simple_price(self.OWN, self.OTHER, party="IGN", connector=connector)

    def test_own_tariff(self):
        self.assertEqual(Decimal("0.4719"), self.ignitis("OWN"))

    def test_tariff_of_another_party(self):
        self.assertIsNone(self.ignitis("OTHER"))
        self.assertEqual({"tariff: of another party": 1}, self.problems)

    def test_own_tariff_without_the_blocking_fee(self):
        bare = tariff(element(energy("0.3900")), party="IGN")
        self.assertIsNone(self.price(bare, party="IGN"))
        self.assertEqual({"tariff: without the blocking fee of the operator": 1}, self.problems)

    def test_both_kinds_at_one_point(self):
        self.assertIsNone(self.ignitis("OWN", "OTHER"))

    def test_own_tariff_at_a_charger_of_another_operator(self):
        connector = CONNECTOR | {"tariff_ids": ["OWN"]}
        self.assertIsNone(self.price(self.OWN, party="IBG", connector=connector))
        self.assertIsNone(self.price(self.OWN, connector=connector))


class OperatorTest(VialietuvaTest):
    def test_each_listed_operator(self):
        for party, price, expected in (("ELD", "0.3719", "0.4500"), ("008", "0.3400", "0.4114"),
                                       ("LLT", "0.3600", "0.4356")):
            with self.subTest(party):
                found = self.simple_price(tariff(element(energy(price)), party=party), party=party)
                self.assertEqual(Decimal(expected), found)

    def test_listed_operators(self):
        self.assertEqual({"LT*ELD", "LT*008", "LT*LLT", "LT*IGN"}, set(vialietuva.OPERATORS))


if __name__ == "__main__":
    unittest.main()
