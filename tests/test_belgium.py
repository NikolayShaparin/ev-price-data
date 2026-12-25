import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from ev_price_data.model import ComponentKind, Current, TariffUse, Tax
from ev_price_data.prices import price_of
from ev_price_data.sources.belgium import data_time, read_points

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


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

    def test_marks_export_issue_and_deduplicates_evse_ids(self):
        path = self.write_ndjson(
            "BE-001.ndjson",
            [
                _record(
                    evse_uid="BE*EXA*E1",
                    tariff={
                        "currency": "EUR",
                        "issue": "copied_time_fee",
                        "elements": [{"price_components": [{"type": "ENERGY", "price": 0.60, "step_size": 0}]}],
                    },
                ),
                _record(evse_uid="BE-EXA-E1"),  # same normalised ID
            ],
        )
        problems: Counter[str] = Counter()
        [point] = list(read_points([path], problems))
        self.assertEqual(1, problems["point: EVSE ID occurs twice"])
        self.assertIsNone(price_of(point, NOW, {}))

    def test_reads_manifest_generated_at(self):
        index = self.dir / "index.json"
        index.write_text(json.dumps({"generated_at": "2026-12-25T15:07:01.306Z"}), encoding="utf-8")
        self.assertEqual(datetime(2026, 12, 25, 15, 7, 1, 306000, tzinfo=UTC), data_time(index))


if __name__ == "__main__":
    unittest.main()
