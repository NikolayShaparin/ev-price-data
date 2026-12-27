import json
import tempfile
import unittest
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from ev_price_data.checks import PriceLimits, Report, check_dataset
from ev_price_data.dataset import Licence, SourceInfo, content_hash, write_dataset
from ev_price_data.model import ComponentKind
from ev_price_data.sites import build_sites

from .examples import NOW, UNITS_PER_EURO, component, point, tariff

INFO = SourceInfo("Test", "Test credit", Licence("CC0-1.0"), NOW)
LIMITS = PriceLimits(
    Decimal("0.05"), Decimal("2.00"), {kind: Decimal(10) for kind in ComponentKind}, UNITS_PER_EURO
)
ALL = "all/10/544/355.json"
FAST = "fast/6/34/22.json"


class CheckDatasetTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "dataset"
        fees = tariff("0.49", component("1", ComponentKind.START))
        points = [point(fees, power_kw=150, operator="A"), point(operator="B", latitude=48.14)]
        write_dataset(self.directory, build_sites(points, NOW, UNITS_PER_EURO), {"test": INFO}, NOW)

    def check(self, **options: Any) -> Report:
        return check_dataset(self.directory, LIMITS, **options)

    def read(self, path: str) -> Any:
        return json.loads((self.directory / path).read_bytes())

    def change(self, path: str, change: Callable[[Any], object], rehash: bool = True) -> None:
        document = self.read(path)
        change(document)
        content = json.dumps(document).encode()
        (self.directory / path).write_bytes(content)
        if rehash and path != "index.json":
            self.change("index.json", lambda index: index["tiles"].__setitem__(path, content_hash(content)))

    def assert_errors(self, *expected: str, **options: Any) -> None:
        errors = self.check(**options).errors
        for text in expected:
            self.assertTrue(any(text in e for e in errors), f"{text!r} not in {errors}")

    def test_valid(self):
        self.assertEqual(Report(), self.check(previous_index=self.read("index.json")))

    def test_no_index(self):
        (self.directory / "index.json").unlink()
        self.assert_errors("index.json: cannot be read")

    def test_broken_index(self):
        (self.directory / "index.json").write_bytes(b"{")
        self.assert_errors("index.json: not valid JSON")

    def test_incomplete_index(self):
        self.change("index.json", lambda i: (i.pop("licence"), i.update(schema=2), i["sources"]["test"].pop("credit")))
        self.assert_errors("licence is missing", "unusable schema", "source test: credit is missing")

    def test_url_of_a_source(self):
        self.change("index.json", lambda i: i["sources"]["test"].update(url="https://example.org/dataset"))
        self.assertEqual(Report(), self.check())

    def test_url_of_a_source_that_is_not_https(self):
        for url in ("http://example.org", "https://", "https:///path", "example.org", "https://a b", "", 1):
            with self.subTest(url=url):
                self.change("index.json", lambda i: i["sources"]["test"].update(url=url))
                self.assert_errors("source test: unusable url")

    def test_previous_index_without_url(self):
        previous = self.read("index.json")
        self.assertNotIn("url", previous["sources"]["test"])
        self.change("index.json", lambda i: i["sources"]["test"].update(url="https://example.org/dataset"))
        self.assertEqual(Report(), self.check(previous_index=previous))

    def test_source_not_described_or_counted_wrongly(self):
        self.change("index.json", lambda i: i["sources"].clear())
        self.assert_errors("source test is not described")

    def test_wrong_counts(self):
        self.change("index.json", lambda i: (i.update(sites=3), i["sources"]["test"].update(pricedPoints=2)))
        self.assert_errors("states 3 sites", "states 2 pricedPoints")

    def test_missing_and_unlisted_files_and_wrong_hash(self):
        (self.directory / FAST).unlink()
        (self.directory / "extra.json").write_bytes(b"{}")
        self.change(ALL, lambda d: None, rehash=False)
        self.assert_errors(
            f"{FAST}: listed in index.json, but cannot be read",
            "extra.json: not listed",
            f"{ALL}: content does not have the hash",
            "1 priced fast sites are missing",
        )

    def test_other_files(self):
        (self.directory / "history").mkdir()
        (self.directory / "history" / "test.json.gz").write_bytes(b"x")
        self.assert_errors("history/test.json.gz: not listed")
        self.assertEqual([], self.check(other_files=["history/test.json.gz"]).errors)

    def test_path_that_is_no_tile(self):
        self.change("index.json", lambda i: i["tiles"].__setitem__("../x.json", "0"))
        self.assert_errors("not the path of a tile")

    def test_tile_that_is_not_json(self):
        for content in (b"{", b'{"schema": NaN}', b"\xff"):
            with self.subTest(content=content):
                (self.directory / ALL).write_bytes(content)
                self.assert_errors(f"{ALL}: not valid JSON")

    def test_wrong_schema(self):
        def change(tile):
            tile["extra"] = 1
            tile["sites"][0]["classes"][0].update(points=0, current="XX", tariff=5)
            tile["sites"][0]["country"] = None
            tile["sites"][1]["classes"] = []
            tile["tariffs"][0]["prices"][0].update(start=600, end=600)
            tile["tariffs"][0]["fees"][0]["kind"] = "energy"

        self.change(ALL, change)
        self.assert_errors(
            "unknown field extra",
            "unusable points",
            "unusable current",
            "there is no tariff 5",
            "unusable country",
            "unusable classes",
            "end is not after start",
            "unusable kind",
        )

    def test_wrong_types_do_not_stop_the_check(self):
        for value in (None, 5, "x", [], {}, [None], True):
            with self.subTest(value=value):
                self.change(ALL, lambda t: t.update(sites=value, tariffs=value, timeZone=value))
                self.assertTrue(self.check().errors)
                self.change("index.json", lambda i: i.update(sources=value, sites=value))
                self.assertTrue(self.check(previous_index={"sites": value}).errors)

    def test_site_outside_its_tile(self):
        self.change(ALL, lambda t: t["sites"][0].update(lon=13.4))
        self.assert_errors("is not in this tile")

    def test_tesla_operator(self):
        for operator in ("Tesla Germany GmbH", "DE*TSL"):
            with self.subTest(operator=operator):
                self.change(ALL, lambda t: t["sites"][0].update(operator=operator))
                self.assert_errors(f"operated by Tesla: {operator}")

    def test_price_range(self):
        for price, valid in ((50_000, True), (49_999, False), (2_000_000, True), (2_000_001, False)):
            with self.subTest(price=price):
                self.change(ALL, lambda t: t["tariffs"][0]["prices"][0].update(price=price))
                self.assertEqual(valid, not any("plausible" in e for e in self.check().errors))

    def test_reason_for_an_approximate_price(self):
        for value, is_valid in (("card", True), ("roaming", True), ("other", False), (True, False)):
            with self.subTest(value):
                self.setUp()
                self.change(ALL, lambda t: t["tariffs"][0].update(approximate=value))
                errors = self.check().errors
                self.assertEqual(not is_valid, any("approximate" in error for error in errors), errors)

    def test_fee_range_and_unknown_currency(self):
        self.change(ALL, lambda t: t["tariffs"][0]["fees"][0].update(price=10_000_001))
        self.assert_errors("fee: 10.000001 EUR is outside")
        self.change(ALL, lambda t: t["tariffs"][0].update(currency="SEK"))
        self.assert_errors("no exchange rate for SEK")

    def test_no_site(self):
        for path in (ALL, FAST):
            (self.directory / path).unlink()
        self.change("index.json", lambda i: i.update(tiles={}, sources={}, sites=0))
        self.assert_errors("contains no site", "contains no site with a price")

    def test_no_priced_site(self):
        for path in (ALL, FAST):
            self.change(path, lambda t: [c.pop("tariff", None) for s in t["sites"] for c in s["classes"]])
        self.assert_errors("contains no site with a price")

    def test_fewer_sites_than_before(self):
        # The dataset has 2 sites: 30% fewer than 2.857.
        for before, loss, valid in ((2, 0, True), (3, 0, False), (3, 1, True), (10, 8, True), (10, 7, False)):
            with self.subTest(before=before, loss=loss):
                errors = self.check(previous_index={"sites": before}, accepted_loss=loss).errors
                self.assertEqual(valid, not errors, errors)

    def test_loss_of_exactly_30_percent(self):
        points = [point(tariff("0.49"), operator=str(n)) for n in range(7)]
        self.directory = self.directory.parent / "seven"
        write_dataset(self.directory, build_sites(points, NOW, UNITS_PER_EURO), {"test": INFO}, NOW)
        self.assertEqual([], self.check(previous_index={"sites": 10}).errors)
        self.assert_errors("more than 30% fewer", previous_index={"sites": 11})

    def test_previous_index_without_number_of_sites(self):
        report = self.check(previous_index={})
        self.assertEqual([], report.errors)
        self.assertEqual(1, len(report.warnings))

    def test_large_tile_is_a_warning(self):
        # Pseudo-random text hardly compresses.
        name = "".join(content_hash(str(n).encode()) for n in range(40_000))
        self.change(ALL, lambda t: t["sites"][0].update(name=name))
        report = self.check()
        self.assertEqual([], report.errors)
        [warning] = report.warnings
        self.assertIn(ALL, warning)


if __name__ == "__main__":
    unittest.main()
