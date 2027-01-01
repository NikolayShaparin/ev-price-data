import unittest
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

from ev_price_data import ocpi, vat
from ev_price_data.model import ComponentKind, Current, RawTariff, Tax
from ev_price_data.operators import Operator, tariffs_of_listed_operator
from ev_price_data.prices import price_of
from ev_price_data.sources import tii, vialietuva
from tests.examples import NOW, component, point, tariff

CHANGED = datetime(2026, 6, 30, tzinfo=UTC)
OPERATORS = tii.OPERATORS | vialietuva.OPERATORS


def dated(*components: object, party: str = "IE*ESB", tax: Tax = Tax.UNSTATED, **fields: object) -> ocpi.DatedTariff:
    """Without VAT label, as most tariffs of these sources. A bare string is an energy price."""
    return ocpi.DatedTariff(tariff(*components, tax=tax, **fields), CHANGED, party)


class ListedOperatorTest(unittest.TestCase):
    def read(
        self,
        *connectors: list[ocpi.DatedTariff | None],
        party: str = "IE*ESB",
        current: Current | None = Current.DC,
        power_kw: float | None = 150,
    ) -> tuple[tuple[RawTariff, ...], datetime | None]:
        self.problems: Counter[str] = Counter()
        self.country = party[:2]
        self.current, self.power_kw, self.party = current, power_kw, party
        return tariffs_of_listed_operator(
            OPERATORS,
            connectors,
            country=self.country,
            party=party,
            power_kw=power_kw,
            current=current,
            problems=self.problems,
        )

    def price(self, *tariffs: ocpi.DatedTariff, party: str = "IE*ESB", **fields: object) -> Decimal | None:
        """The only published energy price of a point with one connector, None if it is unknown."""
        used, _ = self.read(list(tariffs), party=party, **fields)
        found = price_of(
            point(*used, country=self.country, party=party, current=self.current, power_kw=self.power_kw), NOW, {}
        )
        if found is None:
            return None
        [energy] = found.prices
        return energy.price

    def test_net_price_of_a_listed_operator(self):
        used, updated = self.read([dated("0.78")])
        self.assertEqual(([Tax.NET], CHANGED, {}), ([t.tax for t in used], updated, self.problems))
        self.assertEqual(Decimal("0.8502"), self.price(dated("0.78")))

    def test_operator_not_listed(self):
        self.assertEqual(((), None), self.read([dated("0.78", party="IE*EPO")], party="IE*EPO"))
        self.assertEqual({"tariff: operator not on the list": 1}, self.problems)

    def test_point_without_tariffs(self):
        for connectors in ((), ([],), ([], [])):
            with self.subTest(connectors):
                self.assertEqual(((), None), self.read(*connectors))
                self.assertEqual({}, self.problems)

    def test_tariff_of_another_party(self):
        blocking = component("0.08", ComponentKind.IDLE, from_minute=15)
        for name, tariffs in (
            ("alone", [dated("0.40", party="LT*441", tax=Tax.NET)]),
            ("beside an own one", [dated("0.40", blocking, party="LT*IGN"), dated("0.40", party="LT*441")]),
        ):
            with self.subTest(name):
                self.assertIsNone(self.price(*tariffs, party="LT*IGN"))
                self.assertEqual({"tariff: of another party": 1}, self.problems)

    def test_tariff_of_a_listed_operator_at_the_charger_of_another(self):
        self.assertIsNone(self.price(dated("0.40", party="LT*IGN"), party="LT*ELD"))

    def test_missing_tariff(self):
        self.assertIsNone(self.price(dated("0.78"), None))
        self.assertEqual({"tariff: ID not in the file or not unique": 1}, self.problems)

    def test_connectors_that_differ(self):
        for name, other in (("price", [dated("0.80")]), ("none", [])):
            with self.subTest(name):
                self.assertEqual(((ocpi.UNKNOWN_TARIFF,), None), self.read([dated("0.78")], other))
                self.assertEqual({"tariff: differs between the connectors of a point": 1}, self.problems)

    def test_stated_vat(self):
        for name, value, expected in (
            ("included", dated("0.85", tax=Tax.GROSS), None),
            ("excluded", dated("0.78", tax=Tax.NET), Decimal("0.8502")),
            ("rate of the country", dated(component("0.78", vat="9")), Decimal("0.8502")),
            ("rate as a fraction", dated(component("0.78", vat="0.09")), Decimal("0.8502")),
            ("another rate", dated(component("0.78", vat="23")), None),
        ):
            with self.subTest(name):
                self.assertEqual(expected, self.price(value))

    def test_lowest_price_rounded_to_cents(self):
        # ESB's lowest price for DC is 0.85, and 9% are added.
        for net, expected in (
            ("0.771", None),  # 0.8404
            ("0.7752", None),  # 0.844968
            ("0.775", None),  # 0.84475
            ("0.776", Decimal("0.8458")),
            ("0.78", Decimal("0.8502")),
            ("0.80", Decimal("0.8720")),
            ("0", None),
        ):
            with self.subTest(net):
                self.assertEqual(expected, self.price(dated(net)))

    def test_every_energy_price_counts(self):
        night = component("0.50", start=datetime(2026, 1, 1, 22).time())
        self.assertEqual(((ocpi.UNKNOWN_TARIFF,), None), self.read([dated(night, "0.78")]))

    def test_unreadable_price(self):
        self.assertIsNone(self.price(dated(component(None))))

    def test_lowest_price_by_current(self):
        self.assertEqual(Decimal("0.7194"), self.price(dated("0.66"), current=Current.AC, power_kw=22))
        self.assertIsNone(self.price(dated("0.66"), current=Current.DC))
        self.assertIsNone(self.price(dated("0.90"), current=None))
        self.assertIsNone(self.price(dated("0.90", party="IE*IOY"), party="IE*IOY", current=Current.AC))

    def test_lowest_price_by_power(self):
        # 0.2645, 0.3223 and 0.3872 with 21% are 0.32, 0.39 and 0.47.
        for power_kw, current, net, is_priced in (
            (50, Current.DC, "0.2645", True),
            (45, Current.DC, "0.2645", True),
            (149, Current.DC, "0.2645", True),
            (150, Current.DC, "0.2645", False),
            (150, Current.DC, "0.3223", True),
            (44, Current.DC, "0.3872", False),
            (None, Current.DC, "0.3872", False),
            (22, Current.AC, "0.3872", False),
        ):
            with self.subTest((power_kw, current, net)):
                blocking = component("0.08", ComponentKind.IDLE, from_minute=15)
                found = self.price(
                    dated(net, blocking, party="LT*IGN"), party="LT*IGN", current=current, power_kw=power_kw
                )
                self.assertEqual(is_priced, found is not None)

    def test_missing_blocking_fee(self):
        """Ignitis names one for all its DC chargers, ESB is not marked so."""
        free = component("0", ComponentKind.IDLE, from_minute=15)
        for fees in ((), (free,)):
            with self.subTest(len(fees)):
                self.assertIsNone(self.price(dated("0.3872", *fees, party="LT*IGN"), party="LT*IGN"))
                self.assertEqual({"tariff: without the blocking fee of the operator": 1}, self.problems)
        self.assertIsNotNone(self.price(dated("0.78")))

    def test_only_listed_amounts(self):
        # With 21%: 0.3872, 0.4477, 0.4598 (0.46), 0.4840 (0.48), 0.4901 and 0.5082 (0.51).
        for net, is_priced in (
            ("0.34", True),
            ("0.37", True),
            ("0.38", True),
            ("0.40", False),
            ("0.405", True),
            ("0.42", False),
            ("0.32", False),
        ):
            with self.subTest(net):
                found = self.price(dated(net, party="LT*008"), party="LT*008")
                self.assertEqual(is_priced, found is not None)

    def fees(self, party: str, vat_percent: str | None = None) -> list[tuple[Decimal, int]]:
        """The fees of a tariff with 4.88 per hour without VAT that starts after 60 minutes, and one at once."""
        idle = component(str(Decimal("4.88") / 60), ComponentKind.IDLE, vat=vat_percent, from_minute=60)
        charging = component("0.10", ComponentKind.CHARGING, until_minute=60)
        used, _ = self.read([dated("0.78", charging, idle, party=party)], party=party)
        found = price_of(point(*used, country=party[:2], party=party, current=Current.DC, power_kw=150), NOW, {})
        return [] if found is None else [(f.price, f.after) for f in found.fees]

    def test_rate_of_delayed_time_prices(self):
        # IONITY: 4.88 / 60 * 1.23 = 0.1000; the price from the start keeps 9%. The 0 ends the latter.
        fees = self.fees("IE*IOY")
        self.assertIn((Decimal("0.1090"), 0), fees)
        self.assertIn((Decimal("0.1000"), 60), fees)
        # ESB: 9% for all.
        self.assertIn((Decimal("0.0887"), 60), self.fees("IE*ESB"))

    def test_stated_rate_beside_the_own_one(self):
        self.assertIn((Decimal("0.1000"), 60), self.fees("IE*IOY", vat_percent="23"))
        self.assertEqual([], self.fees("IE*IOY", vat_percent="9"))
        self.assertEqual([], self.fees("IE*ESB", vat_percent="23"))


class OperatorTableTest(unittest.TestCase):
    def test_entries(self):
        for country, operators in (("IE", tii.OPERATORS), ("LT", vialietuva.OPERATORS)):
            for party, operator in operators.items():
                with self.subTest(party):
                    self.assertIsInstance(operator, Operator)
                    self.assertTrue(party.startswith(f"{country}*"))
                    self.assertIn("https://", operator.evidence)
                    self.assertTrue(operator.lowest)
                    self.assertEqual(Decimal(23) if party == "IE*IOY" else None, operator.delayed_time_vat)


class VatTest(unittest.TestCase):
    def test_rates(self):
        for country, expected in (("IE", "1.09"), ("LT", "1.21"), ("DE", "1.19"), ("FI", "1.255")):
            with self.subTest(country):
                self.assertEqual(Decimal(expected), vat.including_vat(Decimal(1), Tax.NET, None, country, Tax.UNSTATED))

    def test_own_rate(self):
        own = Decimal(23)
        for stated, expected in ((None, "1.23"), ("23", "1.23"), ("9", None)):
            with self.subTest(stated):
                found = vat.including_vat(
                    Decimal(1), Tax.NET, None if stated is None else Decimal(stated), "IE", Tax.UNSTATED, own
                )
                self.assertEqual(None if expected is None else Decimal(expected), found)


if __name__ == "__main__":
    unittest.main()
