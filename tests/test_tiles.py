import json
import re
import unittest
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ev_price_data import prices
from ev_price_data.model import Approximate, ComponentKind, Current, TariffUse
from ev_price_data.sites import build_sites
from ev_price_data.tiles import tile_document, timestamp, to_json

from .examples import NOW, UNITS_PER_EURO, component, point, tariff

FORMAT = Path(__file__).parent.parent / "docs" / "format.md"


class TileTest(unittest.TestCase):
    def test_documented_examples(self):
        daytime: dict[str, Any] = dict(start=time(8), end=time(20))
        source = dict(source="ocpdb", sub_source="example")
        common = dict(
            **source,
            operator="Example Energie",
            site_name="Marktplatz",
            updated=datetime(2026, 12, 24, 22, 15, tzinfo=UTC),
        )
        fast = tariff(component("0.69", days=frozenset(range(5)), **daytime), "0.59")
        slow = tariff(
            "0.49",
            component("0.35", ComponentKind.START),
            component("0.10", ComponentKind.MINUTE, from_minute=240, **daytime),
        )
        other_fees = tariff(
            "0.55",
            component("1.00", ComponentKind.MINIMUM),
            component("0.05", ComponentKind.CHARGING),
            component("0.20", ComponentKind.IDLE, from_minute=30, step_seconds=900),
            use=TariffUse.REGULAR,
        )
        card = {("ocpdb", "DE*MUS"): prices.Marking(Approximate.CARD, "test")}
        with patch.dict(prices.APPROXIMATE_PRICES, card):
            sites = build_sites(
                [
                    point(fast, point_id="DE*EXA*E100*1", power_kw=150, current=Current.DC, **common),
                    point(fast, point_id="DE*EXA*E100*2", power_kw=150, current=Current.DC, **common),
                    point(slow, point_id="DE*EXA*E200*1", power_kw=22, current=Current.AC, **common),
                    *2 * [point(operator="Beispielwerke", latitude=48.14012, longitude=11.55811, **source)],
                    point(
                        other_fees,
                        operator="Musterstrom",
                        party="DE*MUS",
                        latitude=48.15,
                        longitude=11.6,
                        power_kw=11,
                        **source,
                    ),
                ],
                NOW,
                UNITS_PER_EURO,
            )
        blocks = re.findall(r"```json\n(.*?)```", FORMAT.read_text(encoding="utf-8"), re.DOTALL)
        all_tile, fast_tile, _index = map(json.loads, blocks[:3])
        self.maxDiff = None
        document = json.loads(to_json(tile_document(sites)))
        self.assertEqual(all_tile, document)
        written_kinds = {fee["kind"] for part in document["tariffs"] for fee in part.get("fees", [])}
        self.assertEqual(set(ComponentKind) - {ComponentKind.ENERGY}, written_kinds)
        self.assertEqual(fast_tile, tile_document([site for site in sites if site.has_priced_fast_class]))

    def test_approximate_and_exact_prices_do_not_share_a_power_class(self):
        roaming = {("test", "DE*ABC"): prices.Marking(Approximate.ROAMING, "test")}
        with patch.dict(prices.APPROXIMATE_PRICES, roaming):
            [site] = build_sites(
                [
                    point(tariff("0.49"), party="DE*ABC", operator="A", power_kw=150),
                    point(tariff("0.49", use=TariffUse.AD_HOC), party="DE*ABC", operator="A", power_kw=150),
                ],
                NOW,
                UNITS_PER_EURO,
            )
        document = tile_document([site])
        self.assertEqual(2, len(document["sites"][0]["classes"]))
        self.assertEqual({None, "roaming"}, {t.get("approximate") for t in document["tariffs"]})

    def test_equal_tariffs_are_stored_once(self):
        sites = build_sites(
            [point(tariff("0.49")), point(tariff("0.49"), latitude=48.2), point(tariff("0.59"), latitude=48.3)],
            NOW,
            UNITS_PER_EURO,
        )
        document = tile_document(sites)
        self.assertEqual([0, 0, 1], [site["classes"][0]["tariff"] for site in document["sites"]])
        self.assertEqual(2, len(document["tariffs"]))

    def test_time_zone_is_stated_only_where_it_differs(self):
        sites = build_sites(
            [point(), point(latitude=48.2), point(latitude=48.3, time_zone="Europe/Zurich")], NOW, UNITS_PER_EURO
        )
        document = tile_document(sites)
        self.assertEqual("Europe/Berlin", document["timeZone"])
        self.assertEqual([None, None, "Europe/Zurich"], [site.get("timeZone") for site in document["sites"]])

    def test_validity(self):
        until = component("0.49", valid_until=date(2027, 1, 1))
        document = tile_document(build_sites([point(tariff(until))], NOW, UNITS_PER_EURO))
        self.assertEqual([{"price": 490000, "validUntil": "2026-12-31T23:00:00Z"}], document["tariffs"][0]["prices"])

    def test_years_have_four_digits_on_every_platform(self):
        class Unpadded(datetime):
            """With "%Y" as on Linux."""

            def strftime(self, format: str) -> str:
                return super().strftime(format.replace("%Y", str(self.year)))

        self.assertEqual("0001-01-01T00:00:00Z", timestamp(Unpadded(1, 1, 1, tzinfo=UTC)))
        self.assertEqual("2026-07-01T12:00:05Z", timestamp(datetime(2026, 7, 1, 14, 0, 5, 9, ZoneInfo("Europe/Berlin"))))

    def test_lone_surrogate_in_an_id(self):
        [site] = build_sites([point(point_id="E1\ud800")], NOW, UNITS_PER_EURO)
        [written] = json.loads(to_json(tile_document([site])))["sites"]
        self.assertEqual(["E1"], written["classes"][0]["ids"])

    def test_power_with_decimals(self):
        for power, written in ((7.36, 7.4), (11.0, 11), (22, 22)):
            document = tile_document(build_sites([point(power_kw=power)], NOW, UNITS_PER_EURO))
            self.assertEqual(json.dumps(written), json.dumps(document["sites"][0]["classes"][0]["kw"]))


if __name__ == "__main__":
    unittest.main()
