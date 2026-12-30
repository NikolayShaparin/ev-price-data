"""Which of several tariffs in OCPDB applies to a point, by the price that the operator's feed assigns to it."""

import unittest
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from ev_price_data.model import ChargingPoint, ComponentKind, Current, Tax, TariffUse
from ev_price_data.prices import price_of
from ev_price_data.sources import germany

from .examples import NOW, component, point, tariff

DAY = timedelta(days=1)
CHOSEN = "point: tariff chosen by the assigned price"
NOT_KNOWN = "point: several tariffs, no assigned price known"
NOT_LISTED = "point: several tariffs, none with the assigned price"


def listed(*tariffs, evse_id: str | None = "DE*ABC*E1*1", **fields) -> ChargingPoint:
    """A point as OCPDB lists it, where a price is marked as ad hoc. A bare string is a gross price per kWh."""
    ready = (tariff(t, use=TariffUse.AD_HOC) if isinstance(t, str) else t for t in tariffs)
    return point(*ready, **{"source": "ocpdb", "sub_source": "datex2_e_clearing_net", "evse_id": evse_id} | fields)


def net(price: str, *fees, **fields):
    """As OCPDB states the prices of this provider."""
    parts = [component(price, tax=Tax.NET), *fees]
    return tariff(*parts, tax=Tax.UNSTATED, use=TariffUse.AD_HOC, **fields)


def assigned(*prices: str | None, evse_id: str = "DEABCE11", **fields) -> ChargingPoint:
    """The same point in the export, which has no label for VAT."""
    tariffs = (tariff(component(price), tax=Tax.UNSTATED, **fields) for price in prices)
    return point(*tariffs, source="charging_export_de", sub_source="mob-echs", evse_id=evse_id)


class AssignedTariffTest(unittest.TestCase):
    def choose(self, listed_point: ChargingPoint, *lookup: ChargingPoint) -> ChargingPoint:
        self.problems: Counter[str] = Counter()
        [result] = germany.with_assigned_tariffs([listed_point], lookup, NOW, self.problems)
        return result

    def price(self, listed_point: ChargingPoint, *lookup: ChargingPoint, now=NOW) -> Decimal | None:
        """The only price per kWh, None if it is unknown."""
        found = price_of(self.choose(listed_point, *lookup), now, {})
        if found is None:
            return None
        [energy] = found.prices
        return energy.price

    def test_the_assigned_one_of_two_prices_is_used(self) -> None:
        for current in (Current.AC, Current.DC):
            for price in ("0.49", "0.69"):
                with self.subTest(current=current, price=price):
                    found = self.price(listed("0.49", "0.69", current=current), assigned(price))
                    self.assertEqual(Decimal(price), found)
                    self.assertEqual({CHOSEN: 1}, dict(self.problems))

    def test_a_net_price_is_compared_including_vat(self) -> None:
        self.assertEqual(Decimal("0.4498"), self.price(listed(net("0.378"), net("0.513")), assigned("0.4498")))
        self.assertIsNone(self.price(listed(net("0.378"), net("0.513")), assigned("0.378")))

    def test_the_tolerance_is_a_tenth_of_a_cent(self) -> None:
        self.assertEqual(Decimal("0.49"), self.price(listed("0.49", "0.69"), assigned("0.491")))
        self.assertIsNone(self.price(listed("0.49", "0.69"), assigned("0.4911")))
        self.assertEqual({NOT_LISTED: 1}, dict(self.problems))

    def test_fees_are_those_of_the_source(self) -> None:
        later = component("0.10", ComponentKind.CHARGING, tax=Tax.GROSS, from_minute=240)
        start = component("0.84", ComponentKind.START, tax=Tax.NET)
        result = self.choose(listed(net("0.40", start, later), net("0.50")), assigned("0.476"))
        found = price_of(result, NOW, {})
        assert found is not None
        self.assertEqual(
            [("start", Decimal("0.9996"), 0), ("charging", Decimal("0.1000"), 240)],
            [(f.kind, f.price, f.after) for f in found.fees],
        )

    def test_the_same_price_with_different_fees_is_unknown(self) -> None:
        fee = component("1", ComponentKind.START, tax=Tax.GROSS)
        self.assertIsNone(self.price(listed("0.49", net("0.411764706", fee), "0.69"), assigned("0.49")))

    def test_the_same_price_with_the_same_fees_is_known(self) -> None:
        other = tariff("0.49", use=TariffUse.AD_HOC, valid_from=NOW - DAY)
        self.assertEqual(Decimal("0.49"), self.price(listed("0.49", other, "0.69"), assigned("0.49")))

    def test_without_an_assigned_price_it_is_unknown(self) -> None:
        contradicting = assigned("0.49"), assigned("0.69")
        cases = {
            "no entry": (),
            "another point": (assigned("0.49", evse_id="DE*ABC*E1*2"),),
            "no price": (assigned(),),
            "unreadable price": (assigned(None),),
            "two prices": (assigned("0.49", "0.69"),),
            "two entries": contradicting,
            "terms that the export marks": (assigned("0.49", unsupported=frozenset({"export issue"})),),
        }
        for name, lookup in cases.items():
            with self.subTest(name):
                before = listed("0.49", "0.69")
                self.assertEqual(before, self.choose(before, *lookup))
                self.assertIsNone(self.price(before, *lookup))
                self.assertEqual({NOT_KNOWN: 1}, dict(self.problems))
        self.assertIsNone(self.price(listed("0.49", "0.69", evse_id=None), assigned("0.49")))

    def test_a_point_with_one_tariff_stays_as_it_is(self) -> None:
        for price in ("0.49", "0.69"):
            self.assertEqual(Decimal("0.49"), self.price(listed("0.49"), assigned(price)))
        self.assertEqual({}, dict(self.problems))

    def test_points_of_other_providers_stay_as_they_are(self) -> None:
        for sub_source in ("datex2_ecomovement", "datex2_enbw"):
            before = listed("0.49", "0.69", sub_source=sub_source)
            self.assertEqual(before, self.choose(before, assigned("0.49")))

    def test_an_unreadable_tariff_keeps_the_price_unknown(self) -> None:
        before = listed("0.49", germany._UNKNOWN_TARIFF)
        self.assertEqual(before, self.choose(before, assigned("0.49")))
        self.assertIsNone(self.price(before, assigned("0.49")))

    def test_rejected_prefixes_stay_rejected(self) -> None:
        for prefix in (*germany._SURCHARGED_E_CLEARING_PREFIXES, *germany._UNCHECKED_E_CLEARING_PREFIXES):
            with self.subTest(prefix):
                evse_id = f"{prefix}E1"
                [ruled] = germany.with_current_rules([listed("0.49", "0.69", evse_id=evse_id)], Counter())
                self.assertIsNone(self.price(ruled, assigned("0.49", evse_id=evse_id)))

    def swm(self, evse_id: str = "DELISECO5568", **fields) -> ChargingPoint:
        return listed("0.49", "0.69", evse_id=evse_id, **{"current": Current.AC, "power_kw": 22.08} | fields)

    def swm_entry(self, price: str = "0.49", evse_id: str = "CO_5568", **fields) -> ChargingPoint:
        return replace(assigned(price, evse_id=evse_id), **{"current": Current.AC, "power_kw": 22.1} | fields)

    def test_swm_is_matched_by_the_end_of_the_id(self) -> None:
        self.assertEqual(Decimal("0.49"), self.price(self.swm(), self.swm_entry()))
        fast = {"current": Current.DC, "power_kw": 150.0}
        self.assertEqual(Decimal("0.69"), self.price(self.swm(**fast), self.swm_entry("0.69", **fast)))
        # At the limits.
        near = self.swm_entry(power_kw=24.08, latitude=48.1351 + 0.00089)
        self.assertEqual(Decimal("0.49"), self.price(self.swm(), near))

    def test_swm_is_not_matched_if_the_entry_differs(self) -> None:
        cases = {
            "other number": self.swm_entry(evse_id="CO_5569"),
            "longer number": self.swm_entry(evse_id="CO_15568"),
            "other current": self.swm_entry(current=Current.DC),
            "unknown current": self.swm_entry(current=None),
            "more power": self.swm_entry(power_kw=24.1),
            "less power": self.swm_entry(power_kw=20.0),
            "unknown power": self.swm_entry(power_kw=None),
            "too far north": self.swm_entry(latitude=48.1351 + 0.00091),
            "too far east": self.swm_entry(longitude=11.582 + 0.00136),
        }
        for name, entry in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.price(self.swm(), entry))
                self.assertEqual({NOT_KNOWN: 1}, dict(self.problems))
        self.assertIsNone(self.price(self.swm(current=None), self.swm_entry(current=None)))

    def test_swm_needs_exactly_one_entry(self) -> None:
        self.assertIsNone(self.price(self.swm(), self.swm_entry(), self.swm_entry()))
        # An entry elsewhere with the same ID is not the charger.
        elsewhere = self.swm_entry("0.69", latitude=50.0)
        self.assertEqual(Decimal("0.49"), self.price(self.swm(), elsewhere, self.swm_entry()))

    def test_the_end_of_the_id_counts_for_swm_only(self) -> None:
        for evse_id in ("DEABCECO5568", "DELISCO5568", "DELIXECO5568", "ATLISECO5568", "CO5568X", "XDELISECO5568"):
            with self.subTest(evse_id):
                self.assertIsNone(self.price(self.swm(evse_id), self.swm_entry()))
        # And only for the IDs that start with CO in the export.
        self.assertIsNone(self.price(self.swm("DELISE5568"), self.swm_entry(evse_id="5568")))

    def test_a_tariff_that_starts_later_is_not_dropped(self) -> None:
        def dated(price: str, **validity):
            return tariff(price, use=TariffUse.AD_HOC, **validity)

        change = NOW + DAY
        before = listed(
            dated("0.49", valid_until=change), dated("0.69", valid_until=change), dated("0.55", valid_from=change)
        )
        result = price_of(self.choose(before, assigned("0.49")), NOW, {})
        assert result is not None
        self.assertEqual([Decimal("0.49"), Decimal("0.55")], [p.price for p in result.prices])
        # One tariff follows the other here, so the source says which one applies.
        follows = listed(dated("0.49", valid_until=change), dated("0.55", valid_from=change))
        self.assertEqual(follows, self.choose(follows, assigned("0.55")))

    def test_points_with_a_choice_count_as_priced(self) -> None:
        points = [listed("0.49", "0.69"), listed("0.49"), listed(), listed("0.49", germany._UNKNOWN_TARIFF)]
        counted = [price_of(p, NOW, {}) is not None for p in germany.with_first_tariffs(points, NOW)]
        self.assertEqual([True, True, False, False], counted)


if __name__ == "__main__":
    unittest.main()
