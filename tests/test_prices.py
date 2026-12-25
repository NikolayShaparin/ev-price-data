import unittest
from datetime import UTC, date, datetime, time
from decimal import Decimal
from unittest.mock import patch

from ev_price_data import prices, vat
from ev_price_data.model import Approximate, ComponentKind, Fee, RawTariff, Tariff, TariffUse, Tax, Window
from ev_price_data.prices import price_of

from .examples import NOW, UNITS_PER_EURO, component, point, tariff

START, MINIMUM = ComponentKind.START, ComponentKind.MINIMUM
MINUTE, CHARGING, IDLE = ComponentKind.MINUTE, ComponentKind.CHARGING, ComponentKind.IDLE
MONDAY, WEEKEND, EVERY_DAY = 1, 0b1100000, 127
MONDAY_TO_FRIDAY = frozenset(range(5))


def resolve(*tariffs: RawTariff, **fields) -> Tariff | None:
    return price_of(point(*tariffs, **fields), NOW, UNITS_PER_EURO)


class PriceTestCase(unittest.TestCase):
    def assert_price(self, expected: str | None, *tariffs: RawTariff, **fields) -> None:
        """Expects one price that always applies, or none at all."""
        result = resolve(*tariffs, **fields)
        if expected is None:
            self.assertIsNone(result)
        else:
            assert result is not None
            self.assertEqual([(Decimal(expected), Window())], [(p.price, p.window) for p in result.prices])

    def assert_rows(self, expected: list[tuple[str, int, int, int]], *tariffs: RawTariff) -> None:
        """Expects these prices with days, start and end."""
        result = resolve(*tariffs)
        assert result is not None
        rows = [(p.price, p.window.days, p.window.start, p.window.end) for p in result.prices]
        self.assertCountEqual([(Decimal(price), *window) for price, *window in expected], rows)

    def fees(self, *tariffs: RawTariff) -> tuple[Fee, ...]:
        result = resolve(*tariffs)
        assert result is not None
        return result.fees


class VatTest(PriceTestCase):
    def test_net_price_with_stated_rate(self):
        self.assert_price("0.42", tariff(component("0.35", vat="20"), tax=Tax.NET), country="FR")

    def test_stated_rate_as_a_fraction(self):
        for rate in ("0.19", "0.190000000000000002220446049250313"):
            with self.subTest(rate):
                self.assert_price("0.476", tariff(component("0.40", vat=rate), tax=Tax.NET), country="DE")
        self.assert_price("0.4324", tariff(component("0.40", vat="0.081"), tax=Tax.NET), country="CH")

    def test_stated_rate_other_than_the_standard_rate(self):
        for rate in ("1.19", "8.5", "7", "21", "0.07"):
            with self.subTest(rate):
                self.assert_price(None, tariff(component("0.40", vat=rate), tax=Tax.NET), country="DE")

    def test_component_with_its_own_label(self):
        mixed = tariff("0.40", component("1.00", START, tax=Tax.GROSS), tax=Tax.NET)
        self.assertEqual([Decimal("1.00")], [fee.price for fee in self.fees(mixed)])

    def test_net_price_without_rate_uses_country_rate(self):
        self.assert_price("0.476", tariff("0.40", tax=Tax.NET), country="DE")

    def test_net_price_without_any_rate(self):
        self.assert_price(None, tariff("0.40", tax=Tax.NET), country="RE")

    def test_unusable_stated_rates(self):
        for rate in ("0", "0.2", "-20", "100", "1E30", "NaN", "Infinity"):
            with self.subTest(rate):
                self.assert_price(None, tariff(component("0.40", vat=rate), tax=Tax.NET))

    def test_gross_price_ignores_stated_rate(self):
        self.assert_price("0.49", tariff(component("0.49", vat="19")))

    def test_result_is_rounded(self):
        self.assert_price("0.49", tariff("0.4118", tax=Tax.NET))

    def test_fees_are_converted_as_well(self):
        net = tariff(component("0.40"), component("1.00", START), component("0.10", MINUTE), tax=Tax.NET)
        self.assertEqual([Decimal("1.19"), Decimal("0.119")], [fee.price for fee in self.fees(net)])


class UnlabelledPriceTest(PriceTestCase):
    TABLE = {
        ("gross", None): vat.Reading(Tax.GROSS, "test"),
        ("parts", "gross"): vat.Reading(Tax.GROSS, "test"),
        ("parts", "gross", "DE*NET"): vat.Reading(Tax.NET, "test"),
        ("parts", "gross", "Unclear"): vat.Reading(Tax.UNSTATED, "test"),
        ("parts", "net"): vat.Reading(Tax.NET, "test"),
    }

    def assert_reading(self, expected: str | None, source: str, sub_source: str | None, **fields) -> None:
        with patch.dict(vat.UNLABELLED_PRICES, self.TABLE, clear=True):
            unlabelled = tariff("0.40", tax=Tax.UNSTATED)
            self.assert_price(expected, unlabelled, source=source, sub_source=sub_source, **fields)

    def test_listed_source(self):
        self.assert_reading("0.40", "gross", None)

    def test_listed_sub_source(self):
        self.assert_reading("0.40", "parts", "gross")
        self.assert_reading("0.476", "parts", "net")

    def test_sub_source_without_entry_is_not_covered_by_its_source(self):
        self.assert_reading(None, "gross", "other")

    def test_entry_of_operator_goes_first(self):
        self.assert_reading("0.476", "parts", "gross", party="DE*NET")
        self.assert_reading("0.476", "parts", "gross", party="DE*NET", operator="Unclear")
        self.assert_reading(None, "parts", "gross", party="DE*ABC", operator="Unclear")
        self.assert_reading("0.40", "parts", "gross", party="DE*ABC", operator="Other")
        self.assert_reading("0.476", "parts", "net", party="DE*NET")

    def test_unlisted_source(self):
        self.assert_reading(None, "unlisted", None)
        self.assert_reading(None, "parts", None)
        self.assert_reading(None, "parts", "other")

    def test_stated_label_goes_before_table(self):
        with patch.dict(vat.UNLABELLED_PRICES, self.TABLE, clear=True):
            self.assert_price("0.476", tariff("0.40", tax=Tax.NET), source="gross")

    def test_rate_of_zero_counts_as_no_label(self):
        with patch.dict(vat.UNLABELLED_PRICES, self.TABLE, clear=True):
            net = tariff(component("0.40", vat="0"), tax=Tax.NET)
            self.assert_price("0.40", net, source="gross")
            self.assert_price("0.476", net, source="parts", sub_source="net")
            self.assert_price(None, net, source="unlisted")

    def test_excluded_sub_source(self):
        with (
            patch.dict(vat.EXCLUDED_SUB_SOURCES, {("ocpdb", "excluded_example"): "test"}),
            patch.dict(vat.UNLABELLED_PRICES, {("ocpdb", "excluded_example"): vat.Reading(Tax.GROSS, "test")}),
        ):
            for tax in Tax:
                with self.subTest(tax):
                    self.assert_price(None, tariff("0.40", tax=tax), source="ocpdb", sub_source="excluded_example")
            self.assert_price("0.40", tariff("0.40"), source="ocpdb", sub_source="datex2_chargecloud")


class ImplausiblePriceTest(PriceTestCase):
    def test_limits(self):
        for price in ("0.05", "2.00"):
            with self.subTest(price):
                self.assert_price(price, tariff(price))
        for price in ("0.00", "0.0499", "2.0001", "-0.40", "NaN"):
            with self.subTest(price):
                self.assert_price(None, tariff(price))

    def test_limits_apply_to_the_price_including_vat(self):
        self.assert_price("0.0595", tariff("0.05", tax=Tax.NET))
        self.assert_price(None, tariff("1.90", tax=Tax.NET))

    def test_limits_apply_to_the_price_in_euros(self):
        self.assert_price("0.047", tariff("0.047", currency="CHF"))
        self.assert_price("1.86", tariff("1.86", currency="CHF"))
        self.assert_price(None, tariff("1.87", currency="CHF"))

    def test_currency_is_kept(self):
        result = resolve(tariff("0.60", currency="CHF"))
        assert result is not None
        self.assertEqual("CHF", result.currency)

    def test_currency_without_rate(self):
        self.assert_price(None, tariff("0.50", currency="DKK"))

    def test_unreadable_price(self):
        self.assert_price(None, tariff(component(None)))

    def test_absurd_numbers(self):
        for number in ("1E30", "1E999999", "1E-999999", "Infinity"):
            with self.subTest(number):
                self.assert_price(None, tariff(number))
                self.assert_price(None, tariff(number, tax=Tax.NET))
                self.assert_price(None, tariff(number, currency="CHF"))
        for number in ("1E30", "1E999999", "Infinity"):
            with self.subTest(number):
                self.assert_price(None, tariff("0.49", component(number, START)))

    def test_limits_of_fees(self):
        for kind, limit in ((START, "10"), (MINIMUM, "10"), (MINUTE, "2"), (CHARGING, "2"), (IDLE, "2")):
            with self.subTest(kind):
                [fee] = self.fees(tariff("0.49", component(limit, kind)))
                self.assertEqual(Decimal(limit), fee.price)
                self.assert_price(None, tariff("0.49", component(limit + ".01", kind)))

    def test_limits_of_fees_are_in_euros(self):
        result = resolve(tariff("0.49", component("9.30", START), currency="CHF"))
        self.assertIsNotNone(result)
        self.assert_price(None, tariff("0.49", component("9.40", START), currency="CHF"))

    def test_limits_apply_to_the_later_steps_of_a_fee(self):
        self.assert_price(None, tariff("0.49", component("6.00", MINUTE, from_minute=240)))

    def test_small_fee_does_not_disappear(self):
        for price in ("0.00004", "1E-30"):
            with self.subTest(price):
                [fee] = self.fees(tariff("0.49", component(price, MINUTE)))
                self.assertEqual(Decimal("0.0001"), fee.price)

    def test_zero_price_at_some_times(self):
        self.assert_rows(
            [("0.49", EVERY_DAY, 360, 1440)],
            tariff(component("0.00", end=time(6)), component("0.49", start=time(6))),
        )

    def test_zero_price_is_not_replaced_by_the_general_price(self):
        self.assert_rows([("0.49", EVERY_DAY, 360, 1440)], tariff(component("0.00", end=time(6)), "0.49"))


class TariffChoiceTest(PriceTestCase):
    def test_ad_hoc_tariff_wins(self):
        self.assert_price("0.59", tariff("0.49"), tariff("0.59", use=TariffUse.AD_HOC))

    def test_ad_hoc_tariff_wins_even_if_unusable(self):
        self.assert_price(None, tariff("0.49"), tariff("0.00", use=TariffUse.AD_HOC))

    def test_several_ad_hoc_tariffs(self):
        ad_hoc = TariffUse.AD_HOC
        self.assert_price("0.59", tariff("0.59", use=ad_hoc), tariff("0.590", use=ad_hoc))
        self.assert_price(None, tariff("0.59", use=ad_hoc), tariff("0.69", use=ad_hoc))

    def test_tariff_for_another_use(self):
        self.assert_price(None, tariff("0.49", use=TariffUse.OTHER))
        self.assert_price("0.59", tariff("0.49", use=TariffUse.OTHER), tariff("0.59"))

    def test_regular_tariff(self):
        regular = tariff("0.49", use=TariffUse.REGULAR)
        self.assert_price(None, regular, party="DE*ABC")
        self.assert_price("0.59", regular, tariff("0.59"), party="DE*ABC")
        with patch.dict(prices.REGULAR_TARIFFS_IN_USE, {("test", "DE*ABC"): "test"}):
            self.assert_price("0.49", regular, party="DE*ABC")
            self.assert_price(None, regular, party="DE*XYZ")
            self.assert_price(None, regular, party="DE*ABC", source="other")
            self.assert_price(None, regular, tariff("0.59"), party="DE*ABC")
            self.assert_price("0.59", regular, tariff("0.59", use=TariffUse.AD_HOC), party="DE*ABC")
            expired = tariff("0.59", use=TariffUse.AD_HOC, valid_until=NOW)
            self.assert_price(None, regular, expired, party="DE*ABC")

    def marked(self, reason, *tariffs, **fields):
        with patch.dict(prices.APPROXIMATE_PRICES, {("test", "DE*ABC"): prices.Marking(reason, "test")}):
            return price_of(point(*tariffs, **{"party": "DE*ABC", **fields}), NOW, UNITS_PER_EURO)

    def test_charging_card_price_of_a_listed_operator(self):
        regular = tariff("0.49", use=TariffUse.REGULAR)
        result = self.marked(Approximate.CARD, regular)
        self.assertEqual(Approximate.CARD, result.approximate)
        self.assertEqual([Decimal("0.49")], [p.price for p in result.prices])
        self.assertIsNone(self.marked(Approximate.CARD, regular, party="DE*XYZ"))
        self.assertIsNone(self.marked(Approximate.CARD, regular, source="other"))

    def test_roaming_price_of_a_listed_operator(self):
        result = self.marked(Approximate.ROAMING, tariff("0.49"))
        self.assertEqual(Approximate.ROAMING, result.approximate)
        # Only a price for a charging card makes `REGULAR` tariffs usable.
        self.assertIsNone(self.marked(Approximate.ROAMING, tariff("0.49", use=TariffUse.REGULAR)))

    def test_ad_hoc_tariff_is_not_approximate(self):
        ad_hoc = tariff("0.59", use=TariffUse.AD_HOC)
        for reason in Approximate:
            with self.subTest(reason):
                result = self.marked(reason, tariff("0.49", use=TariffUse.REGULAR), tariff("0.49"), ad_hoc)
                self.assertIsNone(result.approximate)
                self.assertEqual([Decimal("0.59")], [p.price for p in result.prices])

    def test_price_after_an_expired_ad_hoc_tariff_is_approximate(self):
        expired = tariff("0.59", use=TariffUse.AD_HOC, valid_until=NOW)
        self.assertEqual(Approximate.ROAMING, self.marked(Approximate.ROAMING, expired, tariff("0.49")).approximate)

    def test_other_rules_apply_to_approximate_prices(self):
        for unusable in (tariff("9.99"), tariff("0.49", unsupported=frozenset({"deposit"}))):
            self.assertIsNone(self.marked(Approximate.ROAMING, unusable))

    def test_price_of_an_operator_that_is_not_listed_is_not_marked(self):
        result = price_of(point(tariff("0.49"), party="DE*ABC"), NOW, UNITS_PER_EURO)
        self.assertIsNone(result.approximate)

    def test_unsupported_terms(self):
        unsupported = frozenset({"deposit"})
        self.assert_price(None, tariff("0.49", unsupported=unsupported))
        self.assert_price(None, tariff("0.49", unsupported=unsupported), tariff("0.49"))
        self.assert_price("0.59", tariff("0.49", unsupported=unsupported), tariff("0.59", use=TariffUse.AD_HOC))
        self.assert_price("0.49", tariff("0.59", unsupported=unsupported, valid_until=NOW), tariff("0.49"))

    def test_no_tariff(self):
        self.assert_price(None)
        self.assert_price(None, tariff())

    def test_tariff_without_energy_price(self):
        self.assert_price(None, tariff(component("0.10", MINUTE)))

    def test_contradictory_prices(self):
        self.assert_price(None, tariff("0.49", "0.39"))
        self.assert_price(None, tariff("0.49", "0.00"))
        self.assert_price(None, tariff("0.49"), tariff("0.39"))

    def test_same_price_twice(self):
        self.assert_price("0.49", tariff("0.49", "0.49"), tariff("0.49"))

    def test_tariffs_that_differ_only_in_a_fee(self):
        self.assert_price(None, tariff("0.49"), tariff("0.49", component("0.35", START)))

    def test_tariffs_for_different_times(self):
        self.assert_rows(
            [("0.49", EVERY_DAY, 0, 720), ("0.59", EVERY_DAY, 720, 1440)],
            tariff(component("0.49", end=time(12))),
            tariff(component("0.59", start=time(12))),
        )

    def test_different_currencies(self):
        self.assert_price(None, tariff("0.49"), tariff("0.49", currency="CHF"))


class ConditionTest(PriceTestCase):
    def test_exception_before_general_price(self):
        self.assert_rows(
            [("0.39", EVERY_DAY, 0, 480), ("0.49", EVERY_DAY, 480, 1200), ("0.39", EVERY_DAY, 1200, 1440)],
            tariff(component("0.49", start=time(8), end=time(20)), "0.39"),
        )

    def test_general_price_before_exception(self):
        self.assert_rows(
            [("0.39", EVERY_DAY, 0, 480), ("0.39", EVERY_DAY, 1200, 1440)],
            tariff("0.39", component("0.49", start=time(8), end=time(20))),
        )

    def test_overlapping_conditions_of_which_none_is_narrower(self):
        self.assert_rows(
            [("0.59", 31, 0, 480), ("0.49", WEEKEND, 480, 1440)],
            tariff(component("0.59", days=MONDAY_TO_FRIDAY), component("0.49", start=time(8))),
        )

    def test_weekdays(self):
        self.assert_rows(
            [("0.59", 31, 0, 1440), ("0.49", WEEKEND, 0, 1440)],
            tariff(component("0.59", days=MONDAY_TO_FRIDAY), component("0.49", days=frozenset({5, 6}))),
        )

    def test_price_at_some_times_only(self):
        self.assert_rows([("0.49", EVERY_DAY, 480, 1440)], tariff(component("0.49", start=time(8))))

    def test_overnight_range(self):
        self.assert_rows(
            [("0.39", EVERY_DAY, 0, 360), ("0.49", EVERY_DAY, 360, 1320), ("0.39", EVERY_DAY, 1320, 1440)],
            tariff(component("0.39", start=time(22), end=time(6)), "0.49"),
        )

    def test_overnight_range_on_one_weekday(self):
        """The hours after midnight can belong to Monday or Tuesday, so both are unknown."""
        self.assert_rows(
            [
                ("0.49", 0b1111100, 0, 1440),
                ("0.49", MONDAY, 360, 1320),
                ("0.49", 0b10, 360, 1440),
                ("0.39", MONDAY, 1320, 1440),
            ],
            tariff(component("0.39", days=frozenset({0}), start=time(22), end=time(6)), "0.49"),
        )

    def test_overnight_range_on_adjacent_weekdays(self):
        result = resolve(tariff(component("0.39", days=MONDAY_TO_FRIDAY, start=time(22), end=time(6))))
        assert result is not None
        windows = [(p.window.days, p.window.start, p.window.end) for p in result.prices]
        # Tuesday to Friday after midnight is certain; Monday and Saturday are not.
        self.assertCountEqual([(0b11110, 0, 360), (31, 1320, 1440)], windows)

    def test_end_of_the_day(self):
        for end in (time(0), time(23, 59), time(23, 59, 59), None):
            with self.subTest(end):
                self.assert_price("0.49", tariff(component("0.49", start=time(0), end=end)))

    def test_equal_start_and_end(self):
        for moment in (time(8), time(23, 59)):
            with self.subTest(moment):
                self.assert_price(None, tariff(component("0.49", start=moment, end=moment)))

    def test_end_one_minute_before_the_next_start(self):
        self.assert_rows(
            [("0.49", EVERY_DAY, 0, 480), ("0.59", EVERY_DAY, 480, 1200), ("0.49", EVERY_DAY, 1200, 1440)],
            tariff(
                component("0.59", start=time(8), end=time(19, 59)), component("0.49", start=time(20), end=time(7, 59))
            ),
        )

    def test_end_one_minute_before_the_hour_without_a_next_start(self):
        self.assert_rows([("0.59", EVERY_DAY, 480, 1199)], tariff(component("0.59", start=time(8), end=time(19, 59))))

    def test_end_with_seconds(self):
        self.assert_rows(
            [("0.59", EVERY_DAY, 480, 1200)], tariff(component("0.59", start=time(8), end=time(19, 59, 59)))
        )

    def test_battery_level_condition(self):
        battery = frozenset({"min_soc"})
        self.assert_price(None, tariff(component("0.49", other=battery)))
        self.assert_price(None, tariff(component("0.79", other=battery), "0.49"))

    def test_battery_level_condition_at_some_times(self):
        self.assert_rows(
            [("0.49", EVERY_DAY, 720, 1440)],
            tariff(component("0.79", other=frozenset({"min_soc"}), end=time(12)), "0.49"),
        )

    def test_energy_price_that_depends_on_the_length_of_the_session(self):
        self.assert_price(None, tariff(component("0.49", until_minute=30), component("0.59", from_minute=30)))
        self.assert_price(None, tariff(component("0.00", until_minute=30), component("0.49", from_minute=30)))
        self.assert_price(None, tariff(component("0.59", from_minute=30), "0.49"))

    def test_equal_energy_prices_split_by_the_length_of_the_session(self):
        first, last = component("0.49", until_minute=60), component("0.49", from_minute=60)
        self.assert_price("0.49", tariff(first, last))
        self.assert_price("0.49", tariff(first, last, "0.49"))
        self.assert_price("0.49", tariff(first, component("0.49", from_minute=60, until_minute=10**9)))

    def test_energy_prices_that_leave_a_part_of_the_session_open(self):
        for first, last in ((None, 60), (60, None)):
            with self.subTest(first=first, last=last):
                self.assert_price(None, tariff(component("0.49", from_minute=first or 0, until_minute=last)))
        gap = tariff(component("0.49", until_minute=60), component("0.49", from_minute=90))
        self.assert_price(None, gap)

    def test_ranges_that_cannot_be_evaluated(self):
        day = date(2026, 7, 1)
        for conditions in (
            {"until_minute": 0},
            {"from_minute": 60, "until_minute": 60},
            {"from_minute": 240, "until_minute": 60},
            {"from_minute": -5},
            {"until_minute": -5},
            {"valid_from": day, "valid_until": day},
            {"valid_from": date(2027, 1, 1), "valid_until": day},
        ):
            with self.subTest(conditions):
                self.assert_price(None, tariff("0.49", component("0.10", MINUTE, **conditions)))
                self.assert_price(None, tariff(component("0.59", **conditions), "0.49"))
                self.assert_price("0.49", tariff("0.49", component("0.00", MINUTE, **conditions)))


class PowerTest(PriceTestCase):
    SPLIT = tariff(component("0.29", max_power=Decimal(49)), component("0.39", min_power=Decimal(50)))

    def test_only_one_part_can_apply(self):
        self.assert_price("0.29", self.SPLIT, power_kw=22)
        self.assert_price("0.29", self.SPLIT, power_kw=48.9)

    def test_several_parts_can_apply(self):
        """A car can always charge with less than the power of the point."""
        for power in (49, 50, 150, None, 0, float("nan"), float("inf")):
            with self.subTest(power):
                self.assert_price(None, self.SPLIT, power_kw=power)

    def test_limits(self):
        for conditions, power, applies in (
            ({"min_power": Decimal(0)}, 22, True),
            ({"max_power": Decimal("22.1")}, 22, True),
            ({"max_power": Decimal(22)}, 22, None),
            ({"min_power": Decimal(22)}, 22, None),
            ({"min_power": Decimal("22.1")}, 22, False),
            ({"min_power": Decimal(10), "max_power": Decimal(30)}, 22, None),
            ({"min_power": Decimal(30), "max_power": Decimal(40)}, 22, False),
            ({"min_power": Decimal(40), "max_power": Decimal(30)}, 22, None),
            ({"max_power": Decimal(0)}, 22, None),
            ({"min_power": Decimal(-1)}, 22, None),
            ({"min_power": Decimal("NaN")}, 22, None),
            ({"max_power": Decimal("1E999")}, 22, True),
        ):
            with self.subTest(conditions):
                result = resolve(tariff("0.49", component("1.00", START, **conditions)), power_kw=power)
                fees = None if result is None else len(result.fees)
                self.assertEqual({True: 1, False: 0, None: None}[applies], fees)


class ValidityTest(PriceTestCase):
    CHANGE = datetime(2026, 8, 1, tzinfo=UTC)

    def windows(self, *tariffs: RawTariff) -> list[tuple[str, datetime | None, datetime | None]]:
        result = resolve(*tariffs)
        assert result is not None
        return [(f"{p.price:.2f}", p.window.valid_from, p.window.valid_until) for p in result.prices]

    def test_announced_change(self):
        self.assertEqual(
            [("0.49", None, self.CHANGE), ("0.59", self.CHANGE, None)],
            self.windows(tariff("0.49", valid_until=self.CHANGE), tariff("0.59", valid_from=self.CHANGE)),
        )

    def test_expired_tariff(self):
        self.assert_price("0.59", tariff("0.49", valid_until=NOW, use=TariffUse.AD_HOC), tariff("0.59"))
        self.assert_price(None, tariff("0.49", valid_until=NOW))

    def test_change_that_does_not_affect_the_price(self):
        self.assertEqual(
            [("0.49", None, None)],
            self.windows(tariff("0.49", valid_until=self.CHANGE), tariff("0.49", valid_from=self.CHANGE)),
        )

    def test_overlapping_validity(self):
        self.assertEqual(
            [("0.49", None, self.CHANGE)], self.windows(tariff("0.49"), tariff("0.59", valid_from=self.CHANGE))
        )

    def test_dates_are_local_days(self):
        self.assertEqual(
            [("0.49", None, datetime(2026, 7, 31, 22, tzinfo=UTC))],
            self.windows(tariff(component("0.49", valid_until=date(2026, 8, 1)))),
        )

    def test_reversed_validity_of_a_tariff(self):
        """It has certainly ended after the later moment. Before, it is not known whether it applies."""
        self.assertEqual(
            [("0.49", self.CHANGE, None)],
            self.windows(tariff("0.59", valid_from=self.CHANGE, valid_until=NOW), tariff("0.49")),
        )
        self.assert_price("0.49", tariff("0.59", valid_from=NOW, valid_until=NOW), tariff("0.49"))

    def test_exception_for_a_season(self):
        end = datetime(2026, 7, 31, 22, tzinfo=UTC)
        self.assertEqual(
            [("0.39", None, end), ("0.49", end, None)],
            self.windows(tariff(component("0.39", valid_until=date(2026, 8, 1)), "0.49")),
        )


class FeeTest(PriceTestCase):
    def test_all_fees_are_separate(self):
        fees = self.fees(
            tariff("0.49", component("0.35", START), component("0.02", MINUTE), component("0.10", IDLE, from_minute=60))
        )
        self.assertEqual(
            (Fee(START, Decimal("0.35")), Fee(MINUTE, Decimal("0.02")), Fee(IDLE, Decimal("0.10"), 60)), fees
        )

    def test_fee_per_minute_from_the_start_or_later(self):
        self.assertEqual((Fee(MINUTE, Decimal("0.10"), 0),), self.fees(tariff("0.49", component("0.10", MINUTE))))
        self.assertEqual(
            (Fee(MINUTE, Decimal("0.10"), 240),), self.fees(tariff("0.49", component("0.10", MINUTE, from_minute=240)))
        )

    def test_blocking_fee_written_as_free_minutes(self):
        fees = self.fees(tariff("0.49", component("0.00", MINUTE, until_minute=240), component("0.10", MINUTE)))
        self.assertEqual((Fee(MINUTE, Decimal("0.10"), 240),), fees)

    def test_fee_listed_after_a_fee_of_zero_without_an_end(self):
        fees = self.fees(tariff("0.49", component("0.00", IDLE), component("0.10", IDLE, from_minute=300)))
        self.assertEqual((Fee(IDLE, Decimal("0.10"), 300),), fees)

    def test_fee_listed_after_a_fee_of_zero_in_the_daytime(self):
        day = {"start": time(7), "end": time(23)}
        fees = self.fees(
            tariff(
                "0.49",
                component("0.00", IDLE),
                component("0.10", IDLE, from_minute=300, **day),
                component("0.00", IDLE, from_minute=1740, **day),
            )
        )
        self.assertEqual((Fee(IDLE, Decimal("0.10"), 300, Window(start=420, end=1380)),), fees)

    def test_later_fee_of_zero_stays_without_effect(self):
        fees = self.fees(
            tariff(
                "0.49",
                component("0.00", IDLE),
                component("0.10", IDLE, from_minute=45),
                component("0.00", IDLE, from_minute=345),
            )
        )
        self.assertEqual((Fee(IDLE, Decimal("0.10"), 45),), fees)

    def test_fee_of_zero_that_cannot_be_read_as_a_placeholder(self):
        later = component("0.10", IDLE, from_minute=60)
        for name, fees in {
            "fee from the start as well": (component("0.00", IDLE), component("0.20", IDLE), later),
            "zero from a later minute": (component("0.00", IDLE, from_minute=30), later),
            "zero at other times": (component("0.00", IDLE, start=time(8), end=time(9)), component("0.20", IDLE), later),
        }.items():
            with self.subTest(name):
                self.assert_price(None, tariff("0.49", *fees))

    def test_fee_that_rises_and_ends(self):
        fees = self.fees(
            tariff(
                "0.49",
                component("0.02", MINUTE, until_minute=60),
                component("0.10", MINUTE, from_minute=60, until_minute=120),
            )
        )
        self.assertEqual(
            [(Decimal("0.02"), 0), (Decimal("0.10"), 60), (Decimal(0), 120)], [(f.price, f.after) for f in fees]
        )

    def test_blocking_fee_in_the_daytime(self):
        fees = self.fees(tariff("0.49", component("0.10", MINUTE, from_minute=240, start=time(8), end=time(20))))
        self.assertEqual((Fee(MINUTE, Decimal("0.10"), 240, Window(start=480, end=1200)),), fees)

    def test_minimum_price_per_session(self):
        self.assertEqual((Fee(MINIMUM, Decimal("0.50")),), self.fees(tariff("0.49", component("0.50", MINIMUM))))
        self.assertEqual((), self.fees(tariff("0.49", component("0.00", MINIMUM))))
        self.assert_price(None, tariff("0.49", component(None, MINIMUM)))
        self.assert_price(None, tariff("0.49", component("0.50", MINIMUM), component("1.00", MINIMUM)))

    def test_billed_blocks(self):
        for seconds, step in ((None, 1), (0, 1), (1, 1), (60, 1), (120, 2), (900, 15), (86400, 1440)):
            with self.subTest(seconds):
                fees = self.fees(tariff("0.49", component("0.10", IDLE, step_seconds=seconds)))
                self.assertEqual((Fee(IDLE, Decimal("0.10"), step=step),), fees)
        for seconds in (-60, 61, 90, 1000, 172800, 10**30):
            with self.subTest(seconds):
                self.assert_price(None, tariff("0.49", component("0.10", IDLE, step_seconds=seconds)))
                self.assert_price("0.49", tariff("0.49", component("0.00", IDLE, step_seconds=seconds)))

    def test_blocks_that_contradict_each_other(self):
        fees = [component("0.10", IDLE, step_seconds=seconds) for seconds in (60, 900)]
        self.assert_price(None, tariff("0.49", *fees))

    def test_equal_fees_while_charging_and_idle_are_one_per_minute(self):
        later = {"from_minute": 60, "step_seconds": 900}
        fees = self.fees(tariff("0.49", component("0.10", CHARGING, **later), component("0.10", IDLE, **later)))
        self.assertEqual((Fee(MINUTE, Decimal("0.10"), 60, step=15),), fees)

    def test_different_fees_while_charging_and_idle_stay_separate(self):
        for idle in (
            component("0.20", IDLE),
            component("0.10", IDLE, from_minute=60),
            component("0.10", IDLE, step_seconds=900),
        ):
            with self.subTest(idle):
                fees = self.fees(tariff("0.49", component("0.10", CHARGING), idle))
                self.assertEqual([CHARGING, IDLE], [fee.kind for fee in fees])
        self.assertEqual((Fee(CHARGING, Decimal("0.10")),), self.fees(tariff("0.49", component("0.10", CHARGING))))

    def test_equal_fees_beside_one_per_minute_stay_separate(self):
        fees = self.fees(tariff("0.49", *(component("0.10", kind) for kind in (MINUTE, CHARGING, IDLE))))
        self.assertEqual([MINUTE, CHARGING, IDLE], [fee.kind for fee in fees])

    def test_equal_fees_at_some_times(self):
        fees = self.fees(tariff("0.49", component("0.10", CHARGING), component("0.10", IDLE, start=time(8))))
        self.assertEqual(
            [
                Fee(CHARGING, Decimal("0.10"), window=Window(end=480)),
                Fee(MINUTE, Decimal("0.10"), window=Window(start=480)),
            ],
            sorted(fees, key=lambda fee: fee.window.start),
        )

    def test_fee_of_zero(self):
        zeros = [component("0.00", kind, other=frozenset({"max_kwh"})) for kind in (START, MINUTE, IDLE)]
        self.assertEqual((), self.fees(tariff("0.49", *zeros)))

    def test_uncertain_fee_makes_the_price_unknown(self):
        for fee in (
            component("0.10", MINUTE, other=frozenset({"min_soc"})),
            component("1.00", START, from_minute=60),
            component("-1.00", START),
            component(None, MINUTE),
        ):
            with self.subTest(fee):
                self.assert_price(None, tariff("0.49", fee))

    def test_contradictory_fees(self):
        self.assert_price(None, tariff("0.49", component("0.35", START), component("1.00", START)))


if __name__ == "__main__":
    unittest.main()
