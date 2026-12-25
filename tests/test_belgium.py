import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from ev_price_data.model import ComponentKind, Current, TariffUse, Tax
from ev_price_data.prices import price_of
from ev_price_data.sources import belgium
from ev_price_data.sources.belgium import data_time, download_files, read_points
from ev_price_data.tesla import without_tesla

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _tariff(*components, element=None, **fields):
    components = components or ({"type": "ENERGY", "price": 0.75, "step_size": 0},)
    return {"currency": "EUR", "elements": [{"price_components": list(components), **(element or {})}], **fields}


def _record(**overrides):
    base = {
        "id": 1,
        "cpo_id": "ecomovement",
        "country": "BE",
        "evse_uid": "BE*EXA*E100*1",
        "connector_id": "1",
        "name": "Example Charge · Grand Place 1",
        "address": "Grand Place 1",
        "lat": 50.8467,
        "lon": 4.3525,
        "power_kw": 150,
        "current_type": "DC",
        "private": False,
        "tariff": {
            "ocpi_id": "T1",
            "currency": "EUR",
            "elements": [
                {
                    "price_components": [
                        {"type": "ENERGY", "price": 0.75, "step_size": 0},
                        {"type": "TIME", "price": 15, "step_size": 0, "after_minutes": 45},
                    ]
                }
            ],
        },
    }
    base.update(overrides)
    return base


class BelgiumAdapterTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)

    def write_ndjson(self, name: str, records: list[object]) -> Path:
        path = self.dir / name
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        return path

    def test_filters_only_allowed_cpos_and_skips_private_and_outside_belgium(self):
        path = self.write_ndjson(
            "BE-001.ndjson",
            [
                _record(evse_uid="BE*EXA*E1", cpo_id="ecomovement"),
                _record(evse_uid="BE*MON*E2", cpo_id="monta"),
                _record(evse_uid="BE*IND*E3", cpo_id="indigo", tariff=None),
                _record(evse_uid="BE*ROD*E4", cpo_id="road"),
                _record(evse_uid="BE*MOB*E5", cpo_id="mobiflow"),
                _record(evse_uid="BE*ENV*E6", cpo_id="energyvision"),
                _record(evse_uid="BE*TSL*E7", cpo_id="tesla"),
                _record(evse_uid="BE*ANT*E8", cpo_id="antwerpen"),
                _record(evse_uid="BE*MON*E9", cpo_id="monta", private=True),
                _record(evse_uid="BE*EXA*E10", lat=48.85, lon=2.35),  # Paris
            ],
        )
        problems: Counter[str] = Counter()
        points = list(read_points([path], problems))
        self.assertEqual(["BE*EXA*E1", "BE*MON*E2", "BE*IND*E3"], [p.evse_id for p in points])
        self.assertEqual(5, problems["point: provider not enabled"])
        self.assertEqual(1, problems["point: private"])
        self.assertEqual(1, problems["point: position not in Belgium"])

    def test_maps_ecomovement_gross_price_and_after_minutes_while_monta_stays_unknown(self):
        path = self.write_ndjson(
            "BE-001.ndjson",
            [
                _record(evse_uid="BE*EXA*E1", cpo_id="ecomovement"),
                _record(evse_uid="BE*MON*E2", cpo_id="monta", name="Op · Site", power_kw=22, current_type="AC"),
                _record(evse_uid="BE*IND*E3", cpo_id="indigo", name="Indigo · Garage", tariff=None),
            ],
        )
        problems: Counter[str] = Counter()
        eco, monta, indigo = list(read_points([path], problems))

        self.assertEqual("charging_export/ecomovement", eco.source_key)
        self.assertEqual("BE", eco.country)
        self.assertEqual("Europe/Brussels", eco.time_zone)
        self.assertEqual("Example Charge", eco.operator)
        self.assertEqual("Grand Place 1", eco.site_name)
        self.assertEqual("BE*EXA", eco.party)
        self.assertEqual(150.0, eco.power_kw)
        self.assertEqual(Current.DC, eco.current)
        self.assertIsNone(eco.updated)
        self.assertEqual(TariffUse.UNSTATED, eco.tariffs[0].use)
        self.assertEqual(Tax.UNSTATED, eco.tariffs[0].components[0].tax)

        eco_tariff = price_of(eco, NOW, {})
        self.assertIsNotNone(eco_tariff)
        assert eco_tariff is not None
        self.assertEqual(Decimal("0.7500"), eco_tariff.prices[0].price)
        self.assertEqual(1, len(eco_tariff.fees))
        self.assertEqual(ComponentKind.CHARGING, eco_tariff.fees[0].kind)
        self.assertEqual(Decimal("0.2500"), eco_tariff.fees[0].price)
        self.assertEqual(45, eco_tariff.fees[0].after)

        # Monta has no confirmed VAT label reading yet, so its price stays unknown.
        self.assertIsNone(price_of(monta, NOW, {}))
        self.assertEqual((), indigo.tariffs)

    def read(self, *records):
        self.problems: Counter[str] = Counter()
        return list(read_points([self.write_ndjson("BE-001.ndjson", list(records))], self.problems))

    def prices(self, point):
        tariff = price_of(point, NOW, {})
        return None if tariff is None else [p.price for p in tariff.prices]

    def test_an_export_issue_on_any_connector_leaves_the_price_unknown(self):
        flagged = _record(tariff=_tariff(issue="copied_time_fee"))
        clean = _record(connector_id="2", evse_uid="BE-EXA-E100-1", tariff=_tariff())
        for records in ((flagged, clean), (clean, flagged)):
            [point] = self.read(*records)
            self.assertIsNone(price_of(point, NOW, {}))
        self.assertEqual(0, self.problems["point: EVSE ID occurs twice"])

    def test_a_point_has_the_greatest_power_of_its_connectors(self):
        slow = _record(power_kw=22, current_type="AC")
        fast = _record(connector_id="2", power_kw=300, current_type="DC")
        for records in ((slow, fast), (fast, slow)):
            [point] = self.read(*records)
            self.assertEqual((300.0, Current.DC), (point.power_kw, point.current))

    def test_contradicting_connector_tariffs_leave_the_price_unknown(self):
        cheap = _record(tariff=_tariff())
        dear = _record(connector_id="2", tariff=_tariff({"type": "ENERGY", "price": 0.99, "step_size": 0}))
        for records in ((cheap, dear), (dear, cheap)):
            [point] = self.read(*records)
            self.assertIsNone(price_of(point, NOW, {}))

    def test_equal_connector_tariffs_in_another_order_give_their_price(self):
        energy = {"type": "ENERGY", "price": 0.3, "step_size": 0}
        time = {"type": "TIME", "price": 3, "step_size": 0, "after_minutes": 300}
        fee = {"type": "FLAT", "price": 0.5, "step_size": 0}
        [point] = self.read(
            _record(tariff=_tariff(energy, time, fee)), _record(connector_id="2", tariff=_tariff(fee, time, energy))
        )
        self.assertEqual([Decimal("0.3000")], self.prices(point))
        tariff = price_of(point, NOW, {})
        assert tariff is not None
        self.assertEqual([ComponentKind.START, ComponentKind.CHARGING], [f.kind for f in tariff.fees])

    def test_an_evse_id_of_two_providers_counts_for_the_first_only(self):
        [point] = self.read(_record(), _record(cpo_id="monta", power_kw=300))
        self.assertEqual(("ecomovement", 150.0), (point.sub_source, point.power_kw))
        self.assertEqual(1, self.problems["point: EVSE ID occurs twice"])

    def test_points_without_evse_id_stay_apart(self):
        self.assertEqual(2, len(self.read(_record(evse_uid=None), _record(evse_uid=None))))

    def test_two_energy_prices_at_once_stay_unknown(self):
        energy = {"type": "ENERGY", "price": 0.6, "step_size": 0}
        [point] = self.read(_record(tariff=_tariff(energy, energy | {"price": 0.7})))
        self.assertIsNone(price_of(point, NOW, {}))

    def test_anything_unknown_in_a_tariff_leaves_the_price_unknown(self):
        energy = {"type": "ENERGY", "price": 0.75, "step_size": 0}
        tariffs = [
            _tariff(min_price={"incl_vat": 5}),
            _tariff(type="REGULAR"),
            _tariff(tax_included="NO"),
            _tariff(end_date_time="2020-01-01T00:00:00Z"),
            _tariff(element={"tariff_type": "x"}),
            _tariff(energy | {"before_minutes": 30}),
            _tariff(energy | {"vat": 21}),
            _tariff(issue=True),
            _tariff(issue=["x"]),
            _tariff(element={"restrictions": {"new_condition": 1}}),
        ]
        for number, tariff in enumerate(tariffs):
            with self.subTest(tariff=tariff):
                [point] = self.read(_record(tariff=tariff, evse_uid=f"BE*EXA*E{number}"))
                self.assertIsNone(price_of(point, NOW, {}))

    def test_an_unreadable_tariff_affects_only_its_point(self):
        energy = {"type": "ENERGY", "price": 0.75, "step_size": 0}
        tariffs = [
            "x",
            _tariff(element={"restrictions": ["x"]}),
            _tariff(element={"restrictions": "x"}),
            _tariff(element={"restrictions": []}),
            _tariff(energy | {"type": ["ENERGY"]}),
            {"currency": "EUR", "elements": ["x"]},
            {"currency": "EUR", "elements": [{"price_components": ["x"]}]},
        ]
        records = [_record(tariff=tariff, evse_uid=f"BE*EXA*E{n}") for n, tariff in enumerate(tariffs)]
        *bad, good = self.read(*records, _record(evse_uid="BE*EXA*GOOD"))
        self.assertEqual([None] * len(tariffs), [self.prices(p) for p in bad])
        self.assertEqual([Decimal("0.7500")], self.prices(good))
        self.assertEqual(len(tariffs), self.problems["tariff: unreadable"])

    def test_an_unreadable_line_affects_only_itself(self):
        path = self.dir / "BE-001.ndjson"
        good = json.dumps(_record()).encode()
        path.write_bytes(b'{"name": "\xff"}\n' + b"not json\n" + good + b"\r\n")
        problems: Counter[str] = Counter()
        self.assertEqual(1, len(list(read_points([path], problems))))
        self.assertEqual(2, problems["point: unreadable"])

    def test_keeps_komen_waasten_and_rejects_the_french_side(self):
        points = self.read(
            _record(evse_uid="BEALLEGO0012451", lat=50.707333, lon=2.883753),
            _record(evse_uid="FR*ARM*E1", lat=50.687, lon=2.881),  # Armentieres
        )
        self.assertEqual(["BEALLEGO0012451"], [p.evse_id for p in points])

    def test_tesla_rows_are_left_out(self):
        points = self.read(_record(cpo_id="tesla"), _record(name="Tesla · Site", evse_uid="BE*TSL*E1"))
        self.assertEqual([], list(without_tesla(points, self.problems)))

    def test_downloads_the_belgian_regions_of_the_manifest(self):
        urls = []

        def fake_download(url, target):
            urls.append(url)
            target.write_text(json.dumps({"regions": ["NL-001", "BE-002", "BE-001", 3]}), encoding="utf-8")

        with patch.object(belgium, "download", side_effect=fake_download):
            index, paths = download_files(self.dir)
        self.assertEqual("index.json", index.name)
        self.assertEqual(["BE-001.ndjson", "BE-002.ndjson"], [p.name for p in paths])
        self.assertEqual(
            [belgium.INDEX_URL, *(belgium.NDJSON_URL.format(region=r) for r in ("BE-001", "BE-002"))], urls
        )

    def test_reads_manifest_generated_at(self):
        index = self.dir / "index.json"
        index.write_text(json.dumps({"generated_at": "2026-12-25T15:07:01.306Z"}), encoding="utf-8")
        self.assertEqual(datetime(2026, 12, 25, 15, 7, 1, 306000, tzinfo=UTC), data_time(index))


if __name__ == "__main__":
    unittest.main()
