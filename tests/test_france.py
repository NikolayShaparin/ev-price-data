import csv
import json
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ev_price_data.model import (
    EVERY_DAY,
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
from ev_price_data.sources.france import data_time, read_points, with_current_rules

NOW = datetime(2026, 7, 1, 12, tzinfo=UTC)
ID = "FRABCE1"

POINT = {
    "nom_operateur": "Exemple",
    "nom_station": "Place du Test",
    "coordonneesXY": "[2.35, 48.85]",
    "id_pdc_itinerance": ID,
    "puissance_nominale": "150.0",
    "prise_type_ef": "False",
    "prise_type_2": "False",
    "prise_type_combo_ccs": "True",
    "prise_type_chademo": "False",
    "date_maj": "2026-06-30",
}


def energy(price: Any = 0.4, **fields: Any) -> dict[str, Any]:
    return {"type": "ENERGY", "price": price, "vat": 20, **fields}


def element(*components: dict[str, Any], **restrictions: Any) -> dict[str, Any]:
    return {"price_components": list(components), "restrictions": restrictions}


def tariff_row(
    *elements: dict[str, Any], start: str = "2026-01-01", end: str = "", ids: tuple[str, ...] = (ID,), **fields: Any
) -> dict[str, str]:
    raw = {"currency": "EUR", "type": "AD_HOC_PAYMENT", "elements": elements, "last_updated": f"{start}T00:00:00Z"}
    return {
        "raw": json.dumps(raw | fields),
        "start": f"{start} 00:00:00+00:00",
        "end": end and f"{end} 00:00:00+00:00",
        "id_pdc_itinerance": json.dumps(ids),
    }


class FranceTest(unittest.TestCase):
    def read(self, points: list[dict[str, str]], tariffs: list[dict[str, str]]) -> list[ChargingPoint]:
        self.problems: Counter[str] = Counter()
        with tempfile.TemporaryDirectory() as directory:
            return list(read_points(*self.write(Path(directory), points, tariffs), self.problems))

    def write(self, directory: Path, points: list[dict[str, str]], tariffs: list[dict[str, str]]) -> tuple[Path, Path]:
        paths = directory / "points.csv", directory / "tariffs.csv"
        for path, rows, example in zip(paths, (points, tariffs), (POINT, tariff_row()), strict=True):
            with path.open("w", encoding="utf-8", newline="") as file:
                writer = csv.DictWriter(file, list(example))
                writer.writeheader()
                writer.writerows(rows)
        return paths

    def point(self, *tariffs: dict[str, str], **fields: str) -> ChargingPoint:
        [point] = self.read([POINT | fields], list(tariffs))
        return point

    def tariff(self, *elements: dict[str, Any], **fields: Any) -> RawTariff:
        [tariff] = self.point(tariff_row(*elements, **fields)).tariffs
        return tariff

    def conditions(self, **restrictions: Any) -> Conditions:
        return self.tariff(element(energy(), **restrictions)).components[0].conditions

    def price(self, *tariffs: dict[str, str]) -> Tariff | None:
        return price_of(self.point(*tariffs), NOW, {})


class DataTimeTest(FranceTest):
    def data_time(self, days: list[str], updates: list[str]) -> datetime:
        points = [POINT | {"date_maj": day} for day in days]
        tariffs = [tariff_row(element(energy()), last_updated=update) for update in updates]
        with tempfile.TemporaryDirectory() as directory:
            return data_time(*self.write(Path(directory), points, tariffs), NOW)

    def test_newest_date_of_a_point(self):
        expected = datetime(2026, 6, 30, tzinfo=ZoneInfo("Europe/Paris"))
        self.assertEqual(expected, self.data_time(["2026-06-30", "2026-06-01"], ["2026-06-29T08:00:00Z"]))

    def test_newest_update_of_a_tariff(self):
        expected = datetime(2026, 6, 30, 8, tzinfo=UTC)
        self.assertEqual(expected, self.data_time(["2026-06-29"], ["2026-06-30T08:00:00Z", "2026-06-01T00:00:00Z"]))

    def test_dates_after_the_run_do_not_count(self):
        expected = datetime(2026, 6, 30, tzinfo=ZoneInfo("Europe/Paris"))
        self.assertEqual(expected, self.data_time(["2026-06-30", "2027-01-01"], ["2026-07-01T12:00:01Z"]))
        self.assertEqual(NOW, self.data_time(["2026-07-02"], ["2027-01-01T00:00:00Z"]))

    def test_run_time_without_a_usable_date(self):
        self.assertEqual(NOW, self.data_time([], []))
        unusable = ["", "yesterday", "0001-01-01"]
        self.assertEqual(NOW, self.data_time(unusable, ["", "0001-01-01T00:00:00Z", "2026-06-30T00:00:00"]))

    def test_unreadable_tariff_is_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            rows = [tariff_row() | {"raw": raw} for raw in ("{", "[]", "{}")]
            self.assertEqual(NOW, data_time(*self.write(Path(directory), [], rows), NOW))


class PointTest(FranceTest):
    def test_placeholder_times_are_unknown(self):
        row = tariff_row(element(energy()), last_updated="0001-01-01T00:00:00Z")
        self.assertIsNone(self.point(row, date_maj="0001-01-01").updated)
        self.assertEqual(datetime(2026, 6, 30, tzinfo=ZoneInfo("Europe/Paris")), self.point(row).updated)

    def test_fields(self):
        self.assertEqual(
            ChargingPoint(
                source="qualicharge",
                country="FR",
                time_zone="Europe/Paris",
                latitude=48.85,
                longitude=2.35,
                point_id=ID,
                evse_id=ID,
                operator="Exemple",
                party="FR*ABC",
                site_name="Place du Test",
                power_kw=150,
                current=Current.DC,
                updated=datetime(2026, 6, 30, tzinfo=ZoneInfo("Europe/Paris")),
            ),
            self.point(),
        )

    def test_tesla_stays_recognisable(self):
        point = self.point(id_pdc_itinerance="FRTSLE1", nom_operateur="Tesla")
        self.assertEqual(("Tesla", "FR*TSL", "FRTSLE1"), (point.operator, point.party, point.evse_id))

    def test_country_and_time_zone_follow_the_position(self):
        for position, expected in {
            "[9.45, 42.70]": ("FR", "Europe/Paris"),
            "[-61.53, 16.24]": ("GP", "America/Guadeloupe"),
            "[-61.07, 14.60]": ("MQ", "America/Martinique"),
            "[-52.33, 4.92]": ("GF", "America/Cayenne"),
            "[55.45, -20.88]": ("RE", "Indian/Reunion"),
            "[45.23, -12.78]": ("YT", "Indian/Mayotte"),
            "[-56.18, 46.78]": ("PM", "America/Miquelon"),
            "[-62.85, 17.90]": ("BL", "America/St_Barthelemy"),
            "[-63.08, 18.07]": ("MF", "America/Marigot"),
            "[166.45, -22.27]": ("NC", "Pacific/Noumea"),
            "[-176.17, -13.28]": ("WF", "Pacific/Wallis"),
            "[-149.57, -17.54]": ("PF", "Pacific/Tahiti"),
            "[-140.10, -8.91]": ("PF", "Pacific/Marquesas"),
            "[-134.97, -23.12]": ("PF", "Pacific/Gambier"),
        }.items():
            with self.subTest(position):
                point = self.point(coordonneesXY=position)
                self.assertEqual(expected, (point.country, point.time_zone))
                ZoneInfo(point.time_zone)

    def test_unusable_points_are_counted_and_skipped(self):
        changes = (
            {},
            {"nom_station": "again"},
            {"id_pdc_itinerance": " "},
            {"coordonneesXY": ""},
            {"coordonneesXY": "[2.35]"},
            {"coordonneesXY": "[0, 0]"},
            {"coordonneesXY": "[NaN, NaN]"},
        )
        self.assertEqual(1, len(self.read([POINT | c for c in changes], [])))
        self.assertEqual(
            {
                "point: ID occurs twice": 1,
                "point: no ID": 1,
                "point: unreadable position": 2,
                "point: position not in France": 2,
            },
            self.problems,
        )

    def test_power(self):
        for text, expected in {"22.08": 22.08, "": None, "x": None, "nan": None, "0.0001": None, "16000": None}.items():
            with self.subTest(text):
                self.assertEqual(expected, self.point(puissance_nominale=text).power_kw)

    def test_current(self):
        for plugs, power, expected in (
            ("2", "22", Current.AC),
            ("ef", "3", Current.AC),
            ("chademo", "50", Current.DC),
            ("combo_ccs 2", "50", Current.DC),
            ("combo_ccs 2", "22", None),
            ("", "22", None),
        ):
            with self.subTest(plugs=plugs, power=power):
                fields = {f"prise_type_{p}": str(p in plugs.split()) for p in ("ef", "2", "combo_ccs", "chademo")}
                self.assertEqual(expected, self.point(puissance_nominale=power, **fields).current)

    def test_time_is_that_of_the_tariff_in_use(self):
        ad_hoc = tariff_row(element(energy()), start="2026-02-01")
        unmarked = tariff_row(element(energy()), start="2026-03-01", type=None)
        self.assertEqual(datetime(2026, 2, 1, tzinfo=UTC), self.point(ad_hoc, unmarked).updated)
        self.assertEqual(datetime(2026, 3, 1, tzinfo=UTC), self.point(unmarked).updated)
        self.assertIsNone(self.point(date_maj="").updated)


class TariffTest(FranceTest):
    def test_components_keep_their_order_and_units(self):
        tariff = self.tariff(
            element({"type": "FLAT", "price": 1, "vat": 20}),
            element(energy(0.4083333333333333)),
            element({"type": "TIME", "price": 6, "vat": 20}),
            element({"type": "PARKING_TIME", "price": 12.0, "vat": 20}),
        )
        vat = Decimal(20)
        self.assertEqual(
            (
                PriceComponent(ComponentKind.START, Decimal(1), vat),
                PriceComponent(ComponentKind.ENERGY, Decimal("0.4083333333333333"), vat),
                PriceComponent(ComponentKind.CHARGING, Decimal("0.1"), vat),
                PriceComponent(ComponentKind.IDLE, Decimal("0.2"), vat),
            ),
            tariff.components,
        )
        self.assertEqual("EUR", tariff.currency)

    def test_tax(self):
        without_rate = {"type": "ENERGY", "price": 0.4}
        for component, included, expected in (
            (energy(), None, Tax.NET),
            (energy(), "NO", Tax.NET),
            (energy(), "YES", Tax.GROSS),
            (without_rate, "NO", Tax.NET),
            (without_rate, "YES", Tax.GROSS),
            (without_rate, None, Tax.UNSTATED),
            (energy(), "N/A", Tax.UNSTATED),
        ):
            with self.subTest(component=component, included=included):
                self.assertEqual(expected, self.tariff(element(component), tax_included=included).tax)

    def test_use(self):
        for name, expected in {
            "AD_HOC_PAYMENT": TariffUse.AD_HOC,
            "REGULAR": TariffUse.REGULAR,
            "PROFILE_CHEAP": TariffUse.OTHER,
            "INVENTED": TariffUse.OTHER,
            None: TariffUse.UNSTATED,
        }.items():
            with self.subTest(name):
                self.assertEqual(expected, self.tariff(element(energy()), type=name).use)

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
                min_power=Decimal(10),
                max_power=Decimal("49.5"),
            ),
            self.conditions(
                day_of_week=["MONDAY", "SUNDAY"],
                start_time="22:00:00",
                end_time="06:00",
                start_date="2026-01-01",
                end_date="2026-02-01",
                min_duration=3600,
                max_duration=13400,
                min_power=10,
                max_power=49.5,
            ),
        )

    def test_no_restriction(self):
        self.assertEqual(Conditions(), self.conditions())
        self.assertEqual(Conditions(), self.conditions(min_kwh=None))
        self.assertEqual(EVERY_DAY, self.conditions(day_of_week=[]).days)
        [component] = self.tariff({"price_components": [energy()], "restrictions": None}).components
        self.assertEqual(Conditions(), component.conditions)

    def test_every_other_restriction_is_named(self):
        for name, value in {
            "min_kwh": 1,
            "max_power": "x",
            "min_vehicle_soc": 80,
            "invented": 0,
            "day_of_week": ["FERIE"],
            "start_time": "dawn",
            "end_date": 5,
            "min_duration": "60",
            "max_duration": -1,
        }.items():
            with self.subTest(name):
                self.assertEqual(Conditions(other=frozenset({name})), self.conditions(**{name: value}))

    def test_unknown_kind_of_price_makes_the_price_unknown(self):
        congestion = {"type": "CONGESTION_TIME", "price": 30, "vat": 20}
        self.assertIsNone(self.price(tariff_row(element(energy()), element(congestion))))

    def test_reservations_are_left_out(self):
        tariff = self.tariff(element(energy(9), reservation="RESERVATION"), element(energy(0.4)))
        self.assertEqual([Decimal("0.4")], [c.price for c in tariff.components])

    def test_unreadable_price(self):
        for price in (None, "x", True, float("nan"), float("inf")):
            with self.subTest(price):
                self.assertIsNone(self.tariff(element(energy(price))).components[0].price)

    def test_minimum_price_per_session(self):
        minimum = ComponentKind.MINIMUM
        for stated, expected in (
            ({"excl_vat": 0.5, "incl_vat": 0.6}, [PriceComponent(minimum, Decimal("0.6"), tax=Tax.GROSS)]),
            ({"excl_vat": 0.5}, [PriceComponent(minimum, Decimal("0.5"), tax=Tax.NET)]),
            ({"excl_vat": 0.5, "incl_vat": 0.5}, [PriceComponent(minimum, Decimal("0.5"), tax=Tax.NET)]),
            ({"excl_vat": 0, "incl_vat": 0}, [PriceComponent(minimum, Decimal(0), tax=Tax.GROSS)]),
            ({"unknown": 1}, [PriceComponent(minimum, None, tax=Tax.NET)]),
            (None, []),
        ):
            with self.subTest(stated):
                self.assertEqual(expected, list(self.tariff(element(energy()), min_price=stated).components[1:]))

    def test_maximum_price_is_ignored(self):
        self.assertIsNotNone(self.price(tariff_row(element(energy()), max_price={"excl_vat": 20})))

    def test_billed_blocks(self):
        parked = {"type": "PARKING_TIME", "price": 6, "vat": 20}
        for step, expected in ((900, 900), (None, None)):
            with self.subTest(step):
                self.assertEqual(
                    expected, self.tariff(element(parked | {"step_size": step})).components[0].step_seconds
                )
        self.assertIsNone(self.tariff(element(energy(step_size=1000))).components[0].step_seconds)

    def test_amounts_without_label_of_operators_known_to_state_net_amounts(self):
        unlabelled = tariff_row(element({"type": "ENERGY", "price": 0.5}))
        for party, expected in (("DRV", [Decimal("0.6")]), ("ZUN", [Decimal("0.6")]), ("PD1", None), ("ABC", None)):
            with self.subTest(party):
                point_id = f"FR{party}E1"
                row = unlabelled | {"id_pdc_itinerance": json.dumps([point_id])}
                result = price_of(self.point(row, id_pdc_itinerance=point_id), NOW, {})
                self.assertEqual(expected, None if result is None else [p.price for p in result.prices])

    def test_energy_price_limited_to_a_day_is_unlimited(self):
        self.assertIsNotNone(self.price(tariff_row(element(energy(), max_duration=86400))))
        self.assertIsNone(self.price(tariff_row(element(energy(), max_duration=86399))))

    def test_large_blocks_of_energy_make_the_price_unknown(self):
        self.assertIsNotNone(self.price(tariff_row(element(energy(step_size=1000)))))
        self.assertIsNone(self.price(tariff_row(element(energy(step_size=1001)))))
        self.assertIsNone(self.price(tariff_row(element(energy(step_size="x")))))

    def test_equal_prices_while_charging_and_parked(self):
        both = [{"type": name, "price": 6, "vat": 20} for name in ("TIME", "PARKING_TIME")]
        price = self.price(tariff_row(element(energy()), element(*both, min_duration=3600)))
        assert price is not None
        self.assertEqual(
            [(ComponentKind.MINUTE, Decimal("0.12"), 60)], [(f.kind, f.price, f.after) for f in price.fees]
        )

    def test_price_including_vat(self):
        price = self.price(tariff_row(element(energy(0.5)), element({"type": "PARKING_TIME", "price": 10, "vat": 20})))
        assert price is not None
        self.assertEqual([Decimal("0.6")], [p.price for p in price.prices])
        self.assertEqual([(ComponentKind.IDLE, Decimal("0.2"))], [(f.kind, f.price) for f in price.fees])


class SuccessionTest(FranceTest):
    OLD, NEW = element(energy(0.3)), element(energy(0.5))

    def energy_prices(self, *tariffs: dict[str, str]) -> list[Decimal] | None:
        price = self.price(*tariffs)
        return None if price is None else [p.price for p in price.prices]

    def test_only_the_newest_version_of_an_id_counts(self):
        for start in ("2026-01-01", "2026-03-01"):
            with self.subTest(start):
                old = tariff_row(self.OLD, id="A")
                new = tariff_row(self.NEW, start=start, id="A", last_updated="2026-03-01T00:00:00Z")
                [tariff] = self.point(new, old).tariffs
                self.assertEqual(Decimal("0.5"), tariff.components[0].price)

    def test_version_without_mark_replaces_the_marked_one_of_the_same_id(self):
        old, new = tariff_row(self.OLD, id="A"), tariff_row(self.NEW, start="2026-03-01", id="A", type=None)
        self.assertEqual([TariffUse.UNSTATED], [t.use for t in self.point(old, new).tariffs])

    def test_tariff_published_again_after_a_new_one(self):
        """It is not known which of them applies, unless they agree."""
        old, again = (tariff_row(self.OLD, start=start, id="A") for start in ("2026-01-01", "2026-03-01"))
        self.assertIsNone(self.energy_prices(old, tariff_row(self.NEW, start="2026-02-01", id="B"), again))
        same = tariff_row(self.OLD, start="2026-02-01", id="B")
        self.assertEqual([Decimal("0.36")], self.energy_prices(old, same, again))

    def test_tariff_published_again_with_a_change_replaces_others(self):
        rows = tariff_row(self.OLD, id="A"), tariff_row(self.OLD, start="2026-02-01", id="B")
        self.assertEqual([Decimal("0.6")], self.energy_prices(*rows, tariff_row(self.NEW, start="2026-03-01", id="A")))

    def test_new_fee_before_an_old_tariff_was_published_again(self):
        def row(tariff_id: str, start: str, energy_price: float, fee: float, party: str) -> dict[str, str]:
            parked = {"type": "PARKING_TIME", "price": fee, "vat": 20}
            return tariff_row(element(energy(energy_price)), element(parked), start=start, id=tariff_id, party_id=party)

        for party, new_energy_price, expected in (("ELC", 0.3, "0.5"), ("ELC", 0.4, None), ("ABC", 0.3, None)):
            with self.subTest(party=party, new_energy_price=new_energy_price):
                price = self.price(
                    row("A", "2026-01-01", 0.3, 20, party),
                    row("B", "2026-02-01", new_energy_price, 25, party),
                    row("A", "2026-03-01", 0.3, 20, party),
                )
                self.assertEqual(expected and [Decimal(expected)], price and [fee.price for fee in price.fees])

    def test_time_is_that_of_the_tariff_that_applies(self):
        rows = [
            tariff_row(element(energy(step_size=step)), start=start, id=tariff_id, party_id="ELC")
            for tariff_id, start, step in (("A", "2026-01-01", 1), ("B", "2026-02-01", 2), ("A", "2026-03-01", 1))
        ]
        self.assertEqual(datetime(2026, 2, 1, tzinfo=UTC), self.point(*rows).updated)

    def test_later_tariff_replaces_earlier_one(self):
        old, new = tariff_row(element(energy(0.3))), tariff_row(element(energy(0.5)), start="2026-03-01")
        tariffs = self.point(new, old).tariffs
        march = datetime(2026, 3, 1, tzinfo=UTC)
        self.assertEqual(
            [(datetime(2026, 1, 1, tzinfo=UTC), march), (march, None)],
            [(t.valid_from, t.valid_until) for t in tariffs],
        )

    def test_ended_tariff_does_not_bring_the_earlier_one_back(self):
        old = tariff_row(element(energy(0.3)))
        self.assertIsNone(self.price(old, tariff_row(element(energy(0.5)), start="2026-03-01", end="2026-04-01")))

    def test_unmarked_tariff_does_not_replace_an_ad_hoc_one(self):
        price = self.price(
            tariff_row(element(energy(0.3))), tariff_row(element(energy(0.5)), start="2026-03-01", type=None)
        )
        assert price is not None
        self.assertEqual([Decimal("0.36")], [p.price for p in price.prices])

    def test_same_start_leaves_the_contradiction(self):
        self.assertIsNone(self.price(tariff_row(element(energy(0.3))), tariff_row(element(energy(0.5)))))
        self.assertEqual(1, len(self.point(tariff_row(element(energy())), tariff_row(element(energy()))).tariffs))

    def test_unreadable_tariff_hides_the_earlier_one(self):
        old = tariff_row(element(energy(0.3)))
        new = tariff_row(element(energy(0.5)), start="2026-03-01")
        for change in ({"raw": "{"}, {"raw": "[]"}, {"raw": "{}"}, {"start": "x"}, {"start": ""}, {"end": "x"}):
            with self.subTest(change):
                self.assertIsNone(self.price(old, new | change))
                self.assertEqual({"tariff: unreadable": 1}, self.problems)

    def test_unreadable_list_of_points_is_counted(self):
        self.assertEqual((), self.point(tariff_row(element(energy())) | {"id_pdc_itinerance": "x"}).tariffs)
        self.assertEqual({"tariff: unreadable list of points": 1}, self.problems)

    def test_tariff_of_other_points_is_ignored(self):
        self.assertEqual((), self.point(tariff_row(element(energy()), ids=("FRABCE2",))).tariffs)


class UnmarkedTariffTest(FranceTest):
    """Points with only unmarked tariffs, beside another point of the same or another operator."""

    def prices(self, *beside: dict[str, str], **other_point: str) -> Tariff | None:
        """The price of the first point, which has an unmarked tariff only. The second has the given ones."""
        unmarked = tariff_row(element(energy(0.4)), type=None)
        points = self.read([POINT, POINT | {"id_pdc_itinerance": "FRABCE2"} | other_point], [unmarked, *beside])
        self.assertIsNotNone(points[0].updated)
        return price_of(points[0], NOW, {})

    def row(self, price: float, **fields: Any) -> dict[str, str]:
        return tariff_row(element(energy(price)), ids=("FRABCE2", "FRXYZE2"), **fields)

    def test_operator_with_different_marked_tariffs(self):
        self.assertIsNone(self.prices(self.row(0.4, type=None), self.row(0.5)))

    def test_operator_with_equal_marked_tariffs(self):
        self.assertIsNotNone(self.prices(self.row(0.4, type=None), self.row(0.4000000001)))

    def test_operator_without_a_point_that_allows_the_comparison(self):
        self.assertIsNotNone(self.prices(self.row(0.5)))
        self.assertIsNotNone(self.prices(self.row(0.5, type=None)))

    def test_another_operator(self):
        other = {"id_pdc_itinerance": "FRXYZE2", "nom_operateur": "Autre"}
        rows = self.row(0.4, type=None), self.row(0.5)
        self.assertIsNotNone(self.prices(*rows, **other))
        self.assertIsNone(self.prices(*rows, **(other | {"nom_operateur": "EXEMPLE"})))


PARIS = ZoneInfo("Europe/Paris")
OLD_PRICES_END = datetime(2027, 2, 1, tzinfo=PARIS)
EBORN = "FREBNE1"
MINIMUM = PriceComponent(ComponentKind.MINIMUM, Decimal("0.50"), tax=Tax.GROSS)
# The amounts without VAT that the source states.
OLD_SLOW, OLD_MEDIUM, FAST = 0.30916667, 0.42, 0.5416667


class EbornTest(FranceTest):
    def eborn(self, price: float = OLD_SLOW, power: str = "22", **fields: Any) -> ChargingPoint:
        row = tariff_row(element(energy(price)), ids=(EBORN,), **fields)
        return self.point(row, id_pdc_itinerance=EBORN, puissance_nominale=power)

    def energy_price(self, point: ChargingPoint, moment: datetime = NOW) -> Decimal | None:
        tariff = price_of(point, moment, {})
        if tariff is None:
            return None
        [price] = tariff.prices
        return price.price

    def test_older_price_up_to_25_kw(self):
        for power in ("3.7", "25"):
            self.assertEqual(Decimal("0.433"), self.energy_price(self.eborn(power=power)), power)

    def test_older_price_above_25_kw_or_at_unknown_power(self):
        for power in ("30", "33", ""):
            self.assertIsNone(self.energy_price(self.eborn(power=power)), power)
        self.assertEqual(1, self.problems["point: price of eborn of 0.371 EUR/kWh unknown above 25 kW"])

    def test_older_medium_price_at_any_power(self):
        for power in ("22", "50", ""):
            self.assertEqual(Decimal("0.573"), self.energy_price(self.eborn(OLD_MEDIUM, power)), power)

    def test_other_amounts_stay(self):
        self.assertEqual(Decimal("0.6500"), self.energy_price(self.eborn(FAST, "120")))
        self.assertEqual(Decimal("0.3720"), self.energy_price(self.eborn(0.31)))

    def test_minimum_per_session(self):
        point = self.eborn()
        self.assertIn(MINIMUM, point.tariffs[0].components)
        fees = price_of(point, NOW, {}).fees
        self.assertEqual([(ComponentKind.MINIMUM, Decimal("0.5"))], [(f.kind, f.price) for f in fees])

    def test_minimum_of_the_source_stays(self):
        point = self.eborn(min_price={"excl_vat": 1, "incl_vat": 1.2})
        minimums = [c.price for c in point.tariffs[0].components if c.kind is ComponentKind.MINIMUM]
        self.assertEqual([Decimal("1.2")], minimums)

    def test_free_charging_has_no_minimum(self):
        self.assertNotIn(MINIMUM, self.eborn(0).tariffs[0].components)

    def test_price_from_before_new_year_is_unknown_from_february_in_local_time(self):
        for price, power in ((OLD_SLOW, "22"), (OLD_MEDIUM, "50"), (FAST, "120")):
            point = self.eborn(price, power)
            self.assertIsNotNone(price_of(point, datetime(2027, 1, 31, 22, 59, tzinfo=UTC), {}))
            self.assertIsNone(price_of(point, datetime(2027, 1, 31, 23, tzinfo=UTC), {}))
        self.assertEqual(OLD_PRICES_END, price_of(point, NOW, {}).prices[0].window.valid_until)

    def test_tariff_updated_after_new_year_is_used_as_stated(self):
        point = self.eborn(0.4, start="2027-01-02")
        later = datetime(2027, 2, 1, tzinfo=UTC)
        self.assertEqual(Decimal("0.4800"), self.energy_price(point, later))
        self.assertIsNone(point.tariffs[0].valid_until)
        self.assertIn(MINIMUM, point.tariffs[0].components)

    def test_older_price_published_again_after_new_year_is_unknown(self):
        for price, power in ((OLD_SLOW, "22"), (OLD_MEDIUM, "50")):
            point = self.eborn(price, power, start="2027-01-02")
            self.assertIsNone(price_of(point, datetime(2027, 2, 1, tzinfo=UTC), {}), price)
            self.assertEqual(1, self.problems["point: older price of eborn in a tariff updated from 2027-01-01 unknown"])
            problems: Counter[str] = Counter()
            self.assertEqual([point], list(with_current_rules([point], problems)))
            self.assertFalse(problems)

    def test_minimum_of_zero_is_replaced(self):
        point = self.eborn(min_price={"excl_vat": 0, "incl_vat": 0})
        minimums = [c for c in point.tariffs[0].components if c.kind is ComponentKind.MINIMUM]
        self.assertEqual([MINIMUM], minimums)
        self.assertEqual(Decimal("0.433"), self.energy_price(point))
        problems: Counter[str] = Counter()
        self.assertEqual([point], list(with_current_rules([point], problems)))
        self.assertFalse(problems)

    def test_unreadable_minimum_keeps_the_price_unknown(self):
        point = self.eborn(min_price={"excl_vat": "x"})
        self.assertEqual([None], [c.price for c in point.tariffs[0].components if c.kind is ComponentKind.MINIMUM])
        self.assertIsNone(self.energy_price(point))
        self.assertEqual([point], list(with_current_rules([point], Counter())))

    def test_new_year_of_the_update_is_that_of_paris(self):
        row = tariff_row(element(energy(FAST)), ids=(EBORN,), last_updated="2026-12-31T23:00:00Z")
        row["start"] = "2026-12-31 23:00:00+00:00"
        self.assertIsNone(self.point(row, id_pdc_itinerance=EBORN).tariffs[0].valid_until)
        row = tariff_row(element(energy(FAST)), ids=(EBORN,), last_updated="2026-12-31T22:59:00Z")
        row["start"] = "2026-12-31 22:59:00+00:00"
        self.assertEqual(OLD_PRICES_END, self.point(row, id_pdc_itinerance=EBORN).tariffs[0].valid_until)

    def test_price_announced_before_new_year_keeps_the_current_one_until_then(self):
        rows = [
            tariff_row(element(energy(OLD_SLOW)), ids=(EBORN,)),
            tariff_row(element(energy(0.5)), ids=(EBORN,), start="2027-01-01", last_updated="2026-12-20T00:00:00Z"),
        ]
        point = self.point(*rows, id_pdc_itinerance=EBORN, puissance_nominale="22")
        self.assertEqual(Decimal("0.433"), self.energy_price(point))
        self.assertIsNone(price_of(point, datetime(2027, 1, 2, tzinfo=UTC), {}))

    def test_points_of_an_earlier_run(self):
        for price, power in ((OLD_SLOW, "22"), (OLD_SLOW, "33"), (OLD_MEDIUM, "50"), (FAST, "120")):
            fresh = self.eborn(price, power)
            as_stated = self.point(tariff_row(element(energy(price))), puissance_nominale=power)
            stored = replace(fresh, tariffs=as_stated.tariffs)
            problems: Counter[str] = Counter()
            [once] = with_current_rules([stored], problems)
            self.assertEqual(fresh, once)
            self.assertTrue(problems)
            problems.clear()
            self.assertEqual([once], list(with_current_rules([once], problems)))
            self.assertFalse(problems)

    def test_another_operator(self):
        rows = [tariff_row(element(energy(OLD_SLOW)))]
        point = self.point(*rows, nom_operateur="EASYCHARGE", puissance_nominale="22")
        self.assertEqual(Decimal("0.3710"), self.energy_price(point))
        self.assertIsNone(point.tariffs[0].valid_until)
        self.assertNotIn(MINIMUM, point.tariffs[0].components)


class PlenitudeTest(FranceTest):
    def test_price_is_unknown(self):
        row = tariff_row(element(energy(0.46)), ids=("FRPLNE1",))
        point = self.point(row, id_pdc_itinerance="FRPLNE1")
        self.assertEqual((), point.tariffs)
        self.assertEqual([1], [n for reason, n in self.problems.items() if "Plenitude" in reason])

    def test_points_of_an_earlier_run(self):
        stored = replace(self.point(tariff_row(element(energy(0.46)))), point_id="FRPLNE1", evse_id="FRPLNE1")
        problems: Counter[str] = Counter()
        [once] = with_current_rules([stored], problems)
        self.assertEqual((), once.tariffs)
        self.assertEqual([once], list(with_current_rules([once], problems)))
        self.assertEqual(1, problems.total())

    def test_plenitude_elsewhere_is_not_affected(self):
        stored = replace(self.point(tariff_row(element(energy(0.46)))), point_id="ITPLNE1", evse_id="IT*PLN*E1")
        self.assertEqual([stored], list(with_current_rules([stored], Counter())))


if __name__ == "__main__":
    unittest.main()
