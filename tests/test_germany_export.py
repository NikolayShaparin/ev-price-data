import hashlib
import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from ev_price_data.model import ComponentKind, Current, Tax
from ev_price_data.prices import price_of
from ev_price_data.sources import belgium, germany_export
from ev_price_data.sources.germany_export import (
    FEEDS,
    Feed,
    data_time,
    download_files,
    read_points,
    with_current_rules,
)
from ev_price_data.vat import UNLABELLED_PRICES, Reading

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
ENERGY = {"type": "ENERGY", "price": 0.59, "step_size": 0}
READINGS = {(germany_export.SOURCE, cpo): Reading(Tax.GROSS, "test") for cpo in germany_export.ALLOWED_CPOS}


def _fee(price, after=None):
    fee = {"type": "TIME", "price": price, "step_size": 0}
    return fee if after is None else fee | {"after_minutes": after}


def _tariff(*components, **fields):
    return {
        "ocpi_id": "1ac",
        "currency": "EUR",
        "elements": [{"price_components": list(components) or [ENERGY]}],
        **fields,
    }


def _record(**overrides):
    base = {
        "id": 1,
        "cpo_id": "mob-enbwag",
        "country": "DE",
        "evse_uid": "DE*EXA*E100*1",
        "connector_id": "1",
        "name": "Example Charge · Main Street 1",
        "address": "Main Street 1",
        "lat": 52.52,
        "lon": 13.405,
        "power_kw": 22,
        "current_type": "AC",
        "private": False,
        "tariff": _tariff(),
    }
    return base | overrides


def _manifest(regions=("DE-001",), generated_at=NOW, content=b"{}\n"):
    entry = {"bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
    return {
        "generated_at": generated_at.isoformat(),
        "regions": list(regions),
        "files": {f"ndjson/{region}.ndjson": entry for region in regions if isinstance(region, str)},
    }


class GermanyExportTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        readings = patch.dict(UNLABELLED_PRICES, READINGS)
        readings.start()
        self.addCleanup(readings.stop)

    def read(self, *records):
        path = self.dir / "DE-001.ndjson"
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
        self.problems: Counter[str] = Counter()
        return list(read_points([path], self.problems))

    def tariff(self, *components, now=NOW, **fields):
        [point] = self.read(_record(tariff=_tariff(*components), **fields))
        return price_of(point, now, {})

    def test_reads_the_fields_of_a_point(self):
        [point] = self.read(_record())
        self.assertEqual("charging_export_de/mob-enbwag", point.source_key)
        self.assertEqual(("DE", "Europe/Berlin"), (point.country, point.time_zone))
        self.assertEqual(("Example Charge", "Main Street 1"), (point.operator, point.site_name))
        self.assertEqual(("DE*EXA*E100*1", "DE*EXA"), (point.evse_id, point.party))
        self.assertEqual((22.0, Current.AC, None), (point.power_kw, point.current, point.updated))

    def test_keeps_only_public_points_of_the_allowed_providers_in_germany(self):
        points = self.read(
            _record(evse_uid="DE*EXA*E1"),
            _record(evse_uid="DE*EXA*E2", cpo_id="mob-echs"),
            _record(evse_uid="DE*EXA*E3", cpo_id="mob-desma"),
            _record(evse_uid="DE*EXA*E4", cpo_id="mob-chargecloudgmbh"),
            _record(evse_uid="DE*EXA*E5", private=True),
            _record(evse_uid="DE*EXA*E6", lat=48.85, lon=2.35),  # Paris
            _record(evse_uid="DE*EXA*E7", lat=None),
        )
        self.assertEqual(["DE*EXA*E1", "DE*EXA*E2"], [p.evse_id for p in points])
        self.assertEqual(
            {
                "point: provider not enabled": 2,
                "point: private": 1,
                "point: position not in Germany": 1,
                "point: unreadable position": 1,
            },
            dict(self.problems),
        )

    def test_an_unreadable_line_affects_only_itself(self):
        path = self.dir / "DE-001.ndjson"
        path.write_bytes(b'{"name": "\xff"}\nnot json\n[]\n\n' + json.dumps(_record()).encode() + b"\r\n")
        problems: Counter[str] = Counter()
        self.assertEqual(1, len(list(read_points([path], problems))))
        self.assertEqual({"point: unreadable": 3}, dict(problems))

    def test_connectors_of_an_evse_make_one_point(self):
        fast = _record(connector_id="2", evse_uid="DE-EXA-E100-1", power_kw=150, current_type="DC")
        for records in ((_record(), fast), (fast, _record())):
            [point] = self.read(*records)
            self.assertEqual((150.0, Current.DC), (point.power_kw, point.current))
            self.assertIsNotNone(price_of(point, NOW, {}))

    def test_contradicting_connector_tariffs_leave_the_price_unknown(self):
        [point] = self.read(_record(), _record(connector_id="2", tariff=_tariff(ENERGY | {"price": 0.79})))
        self.assertIsNone(price_of(point, NOW, {}))

    def test_an_evse_id_of_two_providers_makes_a_point_of_each(self):
        points = self.read(_record(), _record(cpo_id="mob-echs"), _record(connector_id="2", power_kw=50))
        self.assertEqual([("mob-enbwag", 50.0), ("mob-echs", 22.0)], [(p.sub_source, p.power_kw) for p in points])

    def test_points_for_looking_up_are_kept_as_read(self):
        records = (
            _record(evse_uid="DE*TMO*E1"),
            _record(evse_uid="DE*EXA*E1", tariff=_tariff(ENERGY, _fee(3))),
            _record(evse_uid="DE*EXA*E2", lat=48.85, lon=2.35),
        )
        points = self.read(*(r | {"cpo_id": "mob-echs"} for r in records))
        self.assertEqual({}, dict(self.problems))
        self.assertEqual([Decimal("0.59")] * 3, [p.tariffs[0].components[0].price for p in points])

    def test_points_without_evse_id_stay_apart(self):
        self.assertEqual(2, len(self.read(_record(evse_uid=None), _record(evse_uid=None))))

    def test_a_fee_that_starts_later_is_published(self):
        tariff = self.tariff(ENERGY, _fee(6, after=241))
        self.assertEqual([Decimal("0.5900")], [p.price for p in tariff.prices])
        self.assertEqual(
            [(ComponentKind.CHARGING, Decimal("0.1000"), 241)], [(f.kind, f.price, f.after) for f in tariff.fees]
        )

    def test_a_fee_of_zero_leaves_the_price_known(self):
        tariff = self.tariff({"type": "FLAT", "price": 0.5, "step_size": 0}, ENERGY, _fee(0))
        self.assertEqual([ComponentKind.START], [f.kind for f in tariff.fees])

    def test_a_paid_fee_from_the_start_leaves_the_price_unknown(self):
        self.assertIsNone(self.tariff(ENERGY, _fee(3)))
        self.assertIsNone(self.tariff(ENERGY, _fee(3, after=0)))
        self.assertEqual(1, self.problems["point: fee that the export may state incompletely"])

    def test_a_tariff_that_the_export_marks_leaves_the_price_unknown(self):
        [point] = self.read(_record(tariff=_tariff(issue="copied_time_fee")))
        self.assertIsNone(price_of(point, NOW, {}))

    def test_doubted_prices_of_other_german_sources_are_unknown_here_too(self):
        self.assertIsNone(self.tariff(evse_uid="DE*TMO*E1"))
        self.assertEqual(1, self.problems["point: price of TEAG doubted"])

    def test_an_announced_change_ends_the_old_price(self):
        name = "Stadtwerke Stuttgart GmbH · Main Street 1"
        energy = ENERGY | {"price": 0.49}
        self.assertIsNotNone(self.tariff(energy, name=name))
        self.assertIsNone(self.tariff(energy, name=name, now=datetime(2026, 12, 31, 23, 0, tzinfo=UTC)))

    def test_prices_are_unknown_without_a_reading_for_missing_labels(self):
        with patch.dict(UNLABELLED_PRICES):
            for key in READINGS:
                del UNLABELLED_PRICES[key]
            self.assertIsNone(self.tariff())

    def test_the_rules_change_nothing_when_applied_again(self):
        points = self.read(
            _record(evse_uid="DE*EXA*E1", tariff=_tariff(ENERGY, _fee(3))),
            _record(evse_uid="DE*EXA*E2", tariff=_tariff(ENERGY, _fee(6, after=241))),
            _record(
                evse_uid="DE*EXA*E3",
                name="Stadtwerke Stuttgart GmbH · Main Street 1",
                tariff=_tariff(ENERGY | {"price": 0.49}),
            ),
        )
        problems: Counter[str] = Counter()
        self.assertEqual(points, list(with_current_rules(points, problems)))
        self.assertEqual({}, dict(problems))

    def serve(self, *manifests, content=b"{}\n"):
        """A fake download that answers each request for the manifest with the next one, and the last one again."""
        urls, answers = [], list(manifests)

        def fake_download(url, target):
            urls.append(url)
            if url != belgium.INDEX_URL:
                target.write_bytes(content)
                return
            target.write_text(json.dumps(answers.pop(0) if len(answers) > 1 else answers[0]), encoding="utf-8")

        patcher = patch.object(germany_export, "download", side_effect=fake_download)
        patcher.start()
        self.addCleanup(patcher.stop)
        return urls

    def test_downloads_the_german_regions_of_the_manifest(self):
        urls = self.serve(_manifest(regions=["DK-001", "DE-002", "DE-001", 3]))
        index, paths = download_files(self.dir, NOW)
        self.assertEqual("index.json", index.name)
        self.assertEqual(["DE-001.ndjson", "DE-002.ndjson"], [p.name for p in paths])
        self.assertEqual(
            [belgium.INDEX_URL, *(belgium.NDJSON_URL.format(region=r) for r in ("DE-001", "DE-002"))], urls
        )

    def test_a_manifest_without_german_regions_is_an_error(self):
        def fake_download(_url, target):
            target.write_text(json.dumps({"regions": ["BE-001"]}), encoding="utf-8")

        with patch.object(germany_export, "download", side_effect=fake_download), self.assertRaises(ValueError):
            download_files(self.dir)

    def test_files_that_do_not_match_are_downloaded_once_more(self):
        for name, other in (("size", {"bytes": 4}), ("checksum", {"sha256": "0" * 64})):
            with self.subTest(name):
                stale = _manifest()
                stale["files"]["ndjson/DE-001.ndjson"] |= other
                urls = self.serve(stale, _manifest())
                with self.assertLogs("ev_price_data", "WARNING"):
                    download_files(self.dir, NOW)
                self.assertEqual(4, len(urls))

    def test_files_that_still_do_not_match_are_an_error(self):
        urls = self.serve(_manifest(), content=b"{}")
        with self.assertLogs("ev_price_data", "WARNING"), self.assertRaisesRegex(ValueError, "does not match"):
            download_files(self.dir, NOW)
        self.assertEqual(4, len(urls))

    def test_a_manifest_without_size_and_checksum_is_an_error(self):
        good = _manifest()["files"]["ndjson/DE-001.ndjson"]
        for entry in (None, [], {}, good | {"bytes": "3"}, good | {"sha256": "abc"}, good | {"sha256": None}):
            with self.subTest(entry=entry):
                urls = self.serve(_manifest() | {"files": {"ndjson/DE-001.ndjson": entry}})
                with self.assertRaisesRegex(ValueError, "size and checksum"):
                    download_files(self.dir, NOW)
                self.assertEqual([belgium.INDEX_URL], urls)
        self.serve(_manifest() | {"files": None})
        with self.assertRaisesRegex(ValueError, "size and checksum"):
            download_files(self.dir, NOW)

    def test_an_old_export_is_an_error(self):
        urls = self.serve(_manifest(generated_at=NOW - timedelta(days=3)))
        download_files(self.dir, NOW)
        urls.clear()
        with self.assertRaisesRegex(ValueError, "older than 3 days"):
            download_files(self.dir, NOW + timedelta(seconds=1))
        self.assertEqual([belgium.INDEX_URL], urls)
        # Without a given time, the current one counts.
        self.serve(_manifest(generated_at=datetime.now(UTC) - timedelta(days=4)))
        with self.assertRaisesRegex(ValueError, "older than 3 days"):
            download_files(self.dir)

    def test_reads_manifest_generated_at(self):
        index = self.dir / "index.json"
        index.write_text(json.dumps({"generated_at": "2026-12-25T15:07:01.306Z"}), encoding="utf-8")
        self.assertEqual(datetime(2026, 12, 25, 15, 7, 1, 306000, tzinfo=UTC), data_time(index))


class FeedTest(unittest.TestCase):
    COMPLETE = {
        "publisher": "Example GmbH",
        "offer": "1",
        "licence": "CC0-1.0",
        "approval_required": False,
        "approval_required_for_anonymous_access": False,
        "checked": date(2026, 12, 30),
        "confirmed_by": ("Example",),
    }

    def test_a_feed_without_a_complete_entry_cannot_be_enabled(self):
        self.assertFalse(Feed(**self.COMPLETE).lookup_only)
        for name, value in self.COMPLETE.items():
            if value is False:
                continue
            with self.subTest(name):
                with self.assertRaisesRegex(ValueError, name):
                    Feed(**self.COMPLETE | {name: () if name == "confirmed_by" else None if name == "checked" else ""})
                with self.assertRaises(TypeError):
                    Feed(**{key: v for key, v in self.COMPLETE.items() if key != name})

    def test_a_feed_that_may_need_an_approval_cannot_be_enabled(self):
        for name in ("approval_required", "approval_required_for_anonymous_access"):
            for value in (True, None):
                with self.subTest(name, value=value), self.assertRaisesRegex(ValueError, "approval"):
                    Feed(**self.COMPLETE | {name: value})

    def test_enabled_feeds(self):
        self.assertEqual({"mob-enbwag": False, "mob-echs": True}, {cpo: f.lookup_only for cpo, f in FEEDS.items()})


class ReadingTest(unittest.TestCase):
    def test_every_allowed_provider_has_a_gross_reading(self):
        for cpo in germany_export.ALLOWED_CPOS:
            with self.subTest(cpo):
                self.assertEqual(Tax.GROSS, UNLABELLED_PRICES[germany_export.SOURCE, cpo].tax)

if __name__ == "__main__":
    unittest.main()
