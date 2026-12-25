import unittest
from collections import Counter

from ev_price_data.tesla import is_operated_by_tesla, without_tesla

from .examples import point


class TeslaTest(unittest.TestCase):
    def test_operator_name(self):
        for name in (
            "Tesla",
            " TESLA ",
            "Tesla, Inc.",
            "Tesla Motors",
            "Tesla Motors Netherlands B.V.",
            "Tesla Germany GmbH",
            "Tesla Belgium BVBA",
            "Tesla Italy S.r.l.",
            "Tesla Poland sp. z o.o.",
            "Tesla Supercharger",
            "Tesla - Destination Charging",
            "Tesla Partner",
        ):
            with self.subTest(name):
                self.assertTrue(is_operated_by_tesla(point(operator=name)))

    def test_similar_operator_names(self):
        for name in (
            "Teslab",
            "Nikola Tesla Energie",
            "Hotel Tesla",
            "TESLA Blatná, a.s.",
            "Tesla Stropkov",
            "Tesla-Apotheke",
            "Teslas Garage",
            "Westlade",
            "Warmteservice Tes",
            "",
        ):
            with self.subTest(name):
                self.assertFalse(is_operated_by_tesla(point(operator=name)))

    def test_party(self):
        for party in ("TSL", "DE*TSL", "NL-TSL", "ustsl", "FR TSL"):
            with self.subTest(party):
                self.assertTrue(is_operated_by_tesla(point(party=party)))
        for party in ("DE*TSA", "TS*LAB", "DE*ATSL", "DE*TSLX", "DE*XTS", "*"):
            with self.subTest(party):
                self.assertFalse(is_operated_by_tesla(point(party=party)))

    def test_evse_id(self):
        for evse_id in ("DE*TSL*E1*2", "FRTSLE001", "nl-tsl-e5", "TSL*E1", "TSLE1"):
            with self.subTest(evse_id):
                self.assertTrue(is_operated_by_tesla(point(evse_id=evse_id)))
        for evse_id in ("FR*PD1*EITSL", "IT*SLE*E1", "DE*TS1*LE1", "DE*ATS*LE1", "NLALLEGOTSL1"):
            with self.subTest(evse_id):
                self.assertFalse(is_operated_by_tesla(point(evse_id=evse_id)))

    def test_source(self):
        self.assertTrue(is_operated_by_tesla(point(source="tesla")))
        self.assertTrue(is_operated_by_tesla(point(source="ocpdb", sub_source="datex2_tesla")))
        self.assertFalse(is_operated_by_tesla(point(source="ocpdb", sub_source="teslab")))

    def test_recognisable_only_by_its_operator(self):
        supercharger = point(operator="Tesla", site_name="Breukelen, Netherlands", evse_id="1", party="NL*XYZ")
        self.assertTrue(is_operated_by_tesla(supercharger))

    def test_slow_destination_charger(self):
        self.assertTrue(is_operated_by_tesla(point(operator="Tesla", power_kw=11)))

    def test_other_operator_beside_a_supercharger(self):
        problems: Counter[str] = Counter()
        beside = point(operator="Allego", party="NL*ALL", evse_id="NL*ALL*E1", site_name="Tesla Supercharger")
        supercharger = point(operator="Tesla", party="NL*TSL", evse_id="NL*TSL*E1")
        unnamed = point(site_name="Tesla")
        self.assertEqual([beside, unnamed], list(without_tesla([supercharger, beside, unnamed], problems)))
        self.assertEqual({"point: operated by Tesla": 1}, problems)


if __name__ == "__main__":
    unittest.main()
