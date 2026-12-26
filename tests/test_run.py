import gzip
import json
import io
import tempfile
import threading
import unittest
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from ev_price_data import history, run
from ev_price_data.checks import Report
from ev_price_data.dataset import Licence
from ev_price_data.model import ChargingPoint
from ev_price_data.download import DownloadError
from ev_price_data.run import (
    RATES_FILE,
    SFOE_LICENCE,
    SOURCE_DESCRIPTIONS,
    PreviousStateError,
    SourceAdapter,
    SourceDescription,
    run_pipeline,
)

from .examples import NOW, UNITS_PER_EURO, point, tariff

DAY = timedelta(days=1)
URL = "https://pages.invalid/data"
ECB_XML = b"<Envelope><Cube><Cube time='%s'><Cube currency='CHF' rate='0.93'/></Cube></Cube></Envelope>"


def _adapter(name: str, points: list[ChargingPoint], *, data_time: datetime = NOW, is_register: bool = False):
    def fetch(_dir: Path, _problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
        return list(points), data_time

    return SourceAdapter(name, fetch, is_register=is_register)


def _failing_adapter(name: str):
    def fetch(_dir: Path, _problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
        raise RuntimeError("boom")

    return SourceAdapter(name, fetch)


def _points(source: str, count: int = 1) -> list[ChargingPoint]:
    return [
        point(tariff("0.49"), source=source, operator=f"Op {i}", latitude=48.1 + i * 0.001) for i in range(count)
    ]


def _swiss(price: str = "0.55") -> ChargingPoint:
    return point(
        tariff(price, currency="CHF"),
        source="sfoe",
        country="CH",
        time_zone="Europe/Zurich",
        latitude=47.37,
        longitude=8.54,
        operator="CH Op",
    )


def _server(published: Path, broken: dict[str, int] | None = None):
    """Stands in for `download`: serves the files of `published`, or answers with the status in `broken`."""

    def download(url: str, target: Path, **_) -> None:
        rel = url.removeprefix(URL + "/")
        status = (broken or {}).get(rel, 200 if (published / rel).is_file() else 404)
        if status != 200:
            raise DownloadError(f"{url}: status {status}", status)
        target.write_bytes((published / rel).read_bytes())

    return patch.object(run, "download", download)


class RunPipelineTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.descriptions = {
            **SOURCE_DESCRIPTIONS,
            "direct": SourceDescription("Direct", "Direct Credit", Licence("CC0-1.0")),
            "export": SourceDescription("Export", "Export Credit", Licence("ODbL-1.0")),
            "register": SourceDescription("Register", "Register Credit", Licence("ODbL-1.0")),
            "sfoe": SourceDescription("SFOE", "SFOE Credit", Licence("SFOE terms")),
        }

    def run_once(self, name: str, **kwargs):
        output = self.root / name
        work = self.root / f"{name}-work"
        with self.assertLogs("ev_price_data", "INFO") as logs:
            summary = run_pipeline(
                output,
                work,
                units_per_euro=UNITS_PER_EURO,
                descriptions=self.descriptions,
                **kwargs,
            )
        return output, summary, logs.output

    def test_unreadable_state_ends_the_run_while_another_source_is_still_read(self):
        released = threading.Event()
        ended = threading.Event()
        self.addCleanup(released.set)

        def blocked(_directory: Path, _problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
            released.wait(30)
            ended.set()
            return [], NOW

        published = self.root / "published"
        published.mkdir()
        (published / "index.json").write_text(
            json.dumps({"sites": 1, "sources": {"direct": {"points": 1, "pricedPoints": 1}}}), encoding="utf-8"
        )
        with self.assertRaises(PreviousStateError):
            self.run_once(
                "blocked",
                now=NOW,
                main_adapters=(_failing_adapter("direct"), SourceAdapter("export", blocked)),
                sfoe_adapter=None,
                previous_dir=published,
            )
        self.assertFalse(ended.is_set())
        released.set()
        self.assertTrue(ended.wait(10))

    def test_full_run_deduplicates_drops_register_entries_and_separates_sfoe(self):
        shared_evse = "DE*EXA*E100"
        direct_pt = point(tariff("0.49"), source="direct", evse_id=shared_evse, power_kw=150, operator="Op A")
        # Duplicate in export with a different price must be ignored because direct comes first.
        export_dup = point(tariff("0.99"), source="export", evse_id="de-exa-e100", power_kw=150, operator="Op A")
        # Tesla point must be dropped.
        tesla_pt = point(tariff("0.40"), source="direct", operator="Tesla Germany GmbH", latitude=48.15)
        # Register point within 100 m of direct_pt (same fast speed) must be dropped.
        reg_covered = point(source="register", power_kw=150, latitude=48.1352, longitude=11.5821, operator="Reg Near")
        # Register point far away must stay.
        reg_far = point(source="register", power_kw=22, latitude=48.20, longitude=11.60, operator="Reg Far")
        # Swiss point belongs only in the separate sfoe dataset.
        ch_pt = point(tariff("0.55", currency="CHF"), source="sfoe", country="CH", time_zone="Europe/Zurich", latitude=47.37, longitude=8.54, operator="CH Op")

        output, summary, _ = self.run_once(
            "run1",
            now=NOW,
            main_adapters=(
                _adapter("direct", [direct_pt, tesla_pt]),
                _adapter("export", [export_dup]),
                _adapter("register", [reg_covered, reg_far], is_register=True),
            ),
            sfoe_adapter=_adapter("sfoe", [ch_pt]),
        )
        self.assertEqual([], summary.report.errors)
        self.assertIsNotNone(summary.sfoe_report)
        assert summary.sfoe_report is not None
        self.assertEqual([], summary.sfoe_report.errors)

        index = json.loads((output / "index.json").read_bytes())
        self.assertEqual("ODbL-1.0", index["licence"])
        self.assertEqual(2, index["sites"])  # direct_pt + reg_far
        self.assertEqual({"direct", "register"}, set(index["sources"].keys()))

        sfoe_index = json.loads((output / "sfoe" / "index.json").read_bytes())
        self.assertEqual(SFOE_LICENCE.name, sfoe_index["licence"])
        self.assertEqual(1, sfoe_index["sites"])
        self.assertEqual({"sfoe"}, set(sfoe_index["sources"].keys()))

        # History files written for both datasets.
        self.assertTrue((output / "history" / "direct.json.gz").exists())
        self.assertTrue((output / "history" / "register.json.gz").exists())
        self.assertTrue((output / "sfoe" / "history" / "sfoe.json.gz").exists())

    def test_failing_source_reuses_previous_history_and_reapplies_tesla_filter(self):
        good_pt = point(tariff("0.49"), source="direct", operator="Op A", latitude=48.13)
        old_tesla = point(tariff("0.49"), source="direct", operator="Tesla Motors", latitude=48.14)
        old_time = NOW - 2 * DAY
        prev_dir = self.root / "prev"
        history.save(
            prev_dir / "history" / "direct.json.gz",
            history.History(history.Result((good_pt, old_tesla), old_time, old_time, history.Counts(2, 2))),
        )
        (prev_dir / "index.json").write_text(json.dumps({"sites": 1}), encoding="utf-8")

        output, summary, _ = self.run_once(
            "run-fail",
            now=NOW,
            main_adapters=(_failing_adapter("direct"),),
            sfoe_adapter=None,
            previous_dir=prev_dir,
        )
        self.assertEqual([], summary.report.errors)
        self.assertEqual("source failed", summary.source_reasons["direct"])
        index = json.loads((output / "index.json").read_bytes())
        self.assertEqual(1, index["sites"])  # old_tesla stripped on step 6!
        self.assertEqual("2026-06-29T12:00:00Z", index["sources"]["direct"]["updated"])

    def test_sudden_drop_rejected_unless_accept_drop_set(self):
        many = [point(tariff("0.49"), source="direct", operator=f"Op {i}", latitude=48.1 + i * 0.001) for i in range(10)]
        fewer = many[:5]  # 50% drop
        prev_out, prev_summary, _ = self.run_once(
            "prev-drop",
            now=NOW - DAY,
            main_adapters=(_adapter("direct", many),),
            sfoe_adapter=None,
        )
        self.assertEqual([], prev_summary.report.errors)

        rejected_out, rejected_summary, _ = self.run_once(
            "drop-rejected",
            now=NOW,
            main_adapters=(_adapter("direct", fewer),),
            sfoe_adapter=None,
            previous_dir=prev_out,
        )
        self.assertEqual([], rejected_summary.report.errors)
        self.assertEqual("new result is more than 30% lower", rejected_summary.source_reasons["direct"])
        self.assertEqual(10, json.loads((rejected_out / "index.json").read_bytes())["sites"])

        accepted_out, accepted_summary, _ = self.run_once(
            "drop-accepted",
            now=NOW,
            main_adapters=(_adapter("direct", fewer),),
            sfoe_adapter=None,
            previous_dir=prev_out,
            accept_drop=("direct",),
        )
        self.assertEqual([], accepted_summary.report.errors)
        self.assertEqual("lower result accepted manually", accepted_summary.source_reasons["direct"])
        self.assertEqual(5, accepted_summary.accepted_loss)
        self.assertEqual(5, json.loads((accepted_out / "index.json").read_bytes())["sites"])

    def test_history_older_than_14_days_strips_prices_and_damaged_history_ignored(self):
        old_time = NOW - 15 * DAY
        prev_dir = self.root / "prev-old"
        history.save(
            prev_dir / "history" / "direct.json.gz",
            history.History(history.Result((point(tariff("0.49"), source="direct", operator="Op A"),), old_time, old_time, history.Counts(1, 1))),
        )
        (prev_dir / "index.json").write_text(json.dumps({"sites": 1}), encoding="utf-8")

        _, expired_summary, _ = self.run_once(
            "expired",
            now=NOW,
            main_adapters=(_failing_adapter("direct"),),
            sfoe_adapter=None,
            previous_dir=prev_dir,
        )
        # All prices stripped -> check_dataset rejects a dataset with no priced sites!
        self.assertTrue(any("no site with a price" in e for e in expired_summary.report.errors))

        bad_prev = self.root / "prev-bad"
        (bad_prev / "history").mkdir(parents=True)
        (bad_prev / "history" / "direct.json.gz").write_bytes(gzip.compress(b"broken"))
        output, recovered, _ = self.run_once(
            "recovered",
            now=NOW,
            main_adapters=(_adapter("direct", [point(tariff("0.49"), source="direct", operator="Op A")]),),
            sfoe_adapter=None,
            previous_dir=bad_prev,
        )
        self.assertEqual([], recovered.report.errors)
        self.assertEqual("first result", recovered.source_reasons["direct"])
        self.assertEqual(1, json.loads((output / "index.json").read_bytes())["sites"])

    def test_accept_drop_still_rejects_empty_result(self):
        pt = point(tariff("0.49"), source="direct", operator="Op A")
        prev_out, _, _ = self.run_once("prev-empty", now=NOW - DAY, main_adapters=(_adapter("direct", [pt]),), sfoe_adapter=None)
        empty_out, empty_summary, _ = self.run_once(
            "after-empty",
            now=NOW,
            main_adapters=(_adapter("direct", []),),
            sfoe_adapter=None,
            previous_dir=prev_out,
            accept_drop=("all",),
        )
        self.assertEqual([], empty_summary.report.errors)
        self.assertEqual("new result is empty", empty_summary.source_reasons["direct"])
        self.assertEqual(1, json.loads((empty_out / "index.json").read_bytes())["sites"])

    def publish(self, name: str = "published", *, age: timedelta = DAY, direct: int = 1, export: int = 1) -> Path:
        output, _, _ = self.run_once(
            name,
            now=NOW - age,
            main_adapters=(_adapter("direct", _points("direct", direct)), _adapter("export", _points("export", export))),
            sfoe_adapter=_adapter("sfoe", [_swiss()]),
        )
        return output

    def next_run(self, name: str, published: Path | None, *, broken=None, direct=None, export=None, sfoe=None, **kwargs):
        with _server(published or self.root / "nothing", broken):
            return self.run_once(
                name,
                now=NOW,
                main_adapters=(
                    direct or _adapter("direct", _points("direct")),
                    export or _adapter("export", _points("export")),
                ),
                sfoe_adapter=sfoe or _adapter("sfoe", [_swiss()]),
                previous_url=URL,
                **kwargs,
            )

    def test_failing_swiss_source_without_history_leaves_only_switzerland_out(self):
        output, summary, _ = self.next_run("first", None, sfoe=_failing_adapter("sfoe"))
        self.assertEqual([], summary.report.errors)
        self.assertTrue((output / "index.json").exists())
        self.assertFalse((output / "sfoe").exists())
        self.assertIn("sfoe/: left out of this publication", summary.source_warnings)

    def test_expired_swiss_data_stays_without_prices(self):
        published = self.publish(age=15 * DAY)
        output, summary, _ = self.next_run("expired", published, sfoe=_failing_adapter("sfoe"))
        self.assertEqual([], summary.report.errors)
        assert summary.sfoe_report is not None
        self.assertEqual([], summary.sfoe_report.errors)
        index = json.loads((output / "sfoe" / "index.json").read_bytes())
        self.assertEqual(0, index["sources"]["sfoe"]["pricedPoints"])
        self.assertTrue((output / "sfoe" / "history" / "sfoe.json.gz").exists())

    def test_invalid_swiss_dataset_keeps_its_history_and_does_not_block(self):
        published = self.publish()
        check = run.check_dataset

        def fail_swiss(directory: Path, *args, **kwargs) -> Report:
            report = check(directory, *args, **kwargs)
            if directory.name == "sfoe":
                report.errors.append("dataset: broken")
            return report

        with patch.object(run, "check_dataset", fail_swiss):
            output, summary, _ = self.next_run("bad-sfoe", published, sfoe=_adapter("sfoe", [_swiss("0.66")]))
        self.assertEqual([], summary.report.errors)
        assert summary.sfoe_report is not None
        self.assertTrue(summary.sfoe_report.errors)
        self.assertEqual(["history/sfoe.json.gz"], run._files_below(output / "sfoe"))
        self.assertEqual(
            (published / "sfoe" / "history" / "sfoe.json.gz").read_bytes(),
            (output / "sfoe" / "history" / "sfoe.json.gz").read_bytes(),
        )

    def test_exception_in_swiss_dataset_does_not_block(self):
        del self.descriptions["sfoe"]
        output, summary, _ = self.next_run("crash-sfoe", None)
        self.assertEqual([], summary.report.errors)
        self.assertFalse((output / "sfoe").exists())

    def test_missing_published_files_are_a_first_publication(self):
        _, summary, _ = self.next_run("first", None)
        self.assertEqual("first result", summary.source_reasons["direct"])
        self.assertEqual([], summary.source_warnings)

    def test_previous_state_that_cannot_be_downloaded_ends_the_run(self):
        published = self.publish()
        for rel in ("index.json", "history/export.json.gz"):
            for export in (_failing_adapter("export"), None):
                with self.subTest(rel=rel, fails=export is not None), self.assertRaises(PreviousStateError):
                    self.next_run(f"503-{rel[0]}-{export is None}", published, broken={rel: 503}, export=export)

    def test_accepting_every_drop_overrides_a_damaged_index_but_no_failed_download(self):
        published = self.publish()
        with self.assertRaises(PreviousStateError):
            self.next_run("503", published, broken={"index.json": 503}, accept_drop=("all",))
        (published / "index.json").write_bytes(b"broken")
        with self.assertRaises(PreviousStateError):
            self.next_run("damaged", published)
        _, summary, _ = self.next_run("overridden", published, accept_drop=("all",))
        self.assertEqual([], summary.report.errors)

    def test_swiss_state_error_matters_only_without_new_swiss_result(self):
        published = self.publish()
        broken = {"sfoe/history/sfoe.json.gz": 503}
        output, summary, _ = self.next_run("fresh", published, broken=broken)
        self.assertTrue((output / "sfoe" / "index.json").exists())
        self.assertTrue(any("without comparison" in w for w in summary.source_warnings))
        with self.assertRaises(PreviousStateError):
            self.next_run("failed", published, broken=broken, sfoe=_failing_adapter("sfoe"))

    def test_published_source_without_history(self):
        published = self.publish(export=10)
        broken = {"history/export.json.gz": 404}
        for name, export in (("failed", _failing_adapter("export")), ("lower", _adapter("export", _points("export", 2)))):
            with self.subTest(name), self.assertRaises(PreviousStateError):
                self.next_run(name, published, broken=broken, export=export)

        output, summary, _ = self.next_run(
            "complete", published, broken=broken, export=_adapter("export", _points("export", 10))
        )
        self.assertEqual([], summary.report.errors)
        self.assertIn("export is published, but its history is missing", summary.source_warnings)

        output, summary, _ = self.next_run(
            "overridden",
            published,
            broken=broken,
            export=_failing_adapter("export"),
            accept_drop=("export",),
            direct=_adapter("direct", _points("direct", 10)),
        )
        self.assertNotIn("export", json.loads((output / "index.json").read_bytes())["sources"])

    def test_accepting_a_drop_replaces_a_large_source_without_history(self):
        published = self.publish(export=10)
        damaged = self.publish("published-damaged", export=10)
        (damaged / "history" / "export.json.gz").write_bytes(gzip.compress(b"broken"))
        for name, previous, broken, export, sites in (
            ("missing", published, {"history/export.json.gz": 404}, _failing_adapter("export"), 1),
            ("damaged", damaged, None, _failing_adapter("export"), 1),
            ("lower", published, {"history/export.json.gz": 404}, _adapter("export", _points("export", 2)), 2),
        ):
            for accept in ("export", "all"):
                with self.subTest(name, accept=accept):
                    output, summary, _ = self.next_run(
                        f"{name}-{accept}", previous, broken=broken, export=export, accept_drop=(accept,)
                    )
                    self.assertEqual([], summary.report.errors)
                    self.assertEqual(sites, json.loads((output / "index.json").read_bytes())["sites"])

    def test_fewer_prices_do_not_replace_a_source_without_history(self):
        published = self.publish(export=10)
        broken = {"history/export.json.gz": 404}
        points = _points("export", 10)
        for priced, accepted in ((7, True), (6, False)):
            export = _adapter("export", points[:priced] + [replace(p, tariffs=()) for p in points[priced:]])
            with self.subTest(priced=priced):
                if accepted:
                    _, summary, _ = self.next_run("seven", published, broken=broken, export=export)
                    self.assertEqual([], summary.report.errors)
                else:
                    with self.assertRaises(PreviousStateError):
                        self.next_run("six", published, broken=broken, export=export)

    def test_unusable_swiss_state_leaves_only_switzerland_out(self):
        history_file, index_file = "sfoe/history/sfoe.json.gz", "sfoe/index.json"
        failing = _failing_adapter("sfoe")
        published = self.publish()
        damaged = self.publish("damaged-history")
        (damaged / history_file).write_bytes(gzip.compress(b"broken"))
        for name, previous, broken in (("404", published, {history_file: 404}), ("damaged", damaged, None)):
            with self.subTest(name):
                output, summary, _ = self.next_run(f"sfoe-{name}", previous, broken=broken, sfoe=failing)
                self.assertEqual([], summary.report.errors)
                self.assertTrue((output / "index.json").exists())
                self.assertFalse((output / "sfoe").exists())
                self.assertIn("sfoe/: left out of this publication", summary.source_warnings)
                self.assertEqual([], summary.missing_sources)

        (published / index_file).write_bytes(b"broken")
        output, summary, _ = self.next_run("sfoe-index", published, sfoe=failing)
        self.assertEqual([], summary.report.errors)
        self.assertTrue((output / index_file).exists())
        self.assertTrue(any("index.json ignored" in w for w in summary.source_warnings))
        with self.assertRaises(PreviousStateError):
            self.next_run("sfoe-503", published, broken={index_file: 503}, sfoe=failing)

    def test_published_state_is_loaded_before_any_source(self):
        published = self.publish()
        fetched: list[str] = []

        def fetch(_dir: Path, _problems: Counter[str], _now: datetime):
            fetched.append("direct")
            return _points("direct"), NOW

        with self.assertRaises(PreviousStateError):
            self.next_run(
                "late", published, broken={"history/export.json.gz": 503}, direct=SourceAdapter("direct", fetch)
            )
        self.assertEqual([], fetched)

    def with_rule(self, adapter: SourceAdapter, last: int) -> SourceAdapter:
        """The adapter with a rule that hides the prices of all operators after the one with this number."""

        def rule(points, problems: Counter[str]):
            for p in points:
                hidden = int((p.operator or "").split()[1]) > last
                problems["hidden"] += hidden
                yield replace(p, tariffs=()) if hidden else p

        def fetch(directory: Path, problems: Counter[str], now: datetime):
            points, data_time = adapter.fetch(directory, problems, now)
            return list(rule(points, problems)), data_time

        return replace(adapter, fetch=fetch, current_rules=rule)

    def test_rules_of_a_source_apply_to_its_history(self):
        published = self.publish(export=10)
        output, summary, _ = self.next_run(
            "rule-failed", published, export=self.with_rule(_failing_adapter("export"), 3)
        )
        self.assertEqual("source failed", summary.source_reasons["export"])
        self.assertEqual(4, json.loads((output / "index.json").read_bytes())["sources"]["export"]["pricedPoints"])

        # A stricter rule is no drop, but fewer prices under the same rule are.
        _, summary, _ = self.next_run(
            "rule-new", published, export=self.with_rule(_adapter("export", _points("export", 10)), 3)
        )
        self.assertEqual("new result", summary.source_reasons["export"])
        fewer = [replace(p, tariffs=()) if i > 1 else p for i, p in enumerate(_points("export", 10))]
        _, summary, _ = self.next_run("rule-drop", published, export=self.with_rule(_adapter("export", fewer), 3))
        self.assertEqual("new result is more than 30% lower", summary.source_reasons["export"])

    def test_problems_that_need_a_check_are_warnings(self):
        def fetch(_dir: Path, problems: Counter[str], _now: datetime):
            problems.update({"price of A differs": 3, "price of B differs": 1, "other": 5})
            return _points("direct"), NOW

        adapter = SourceAdapter("direct", fetch, warn_about="differs")
        _, summary, _ = self.next_run("check", None, direct=adapter)
        self.assertEqual(
            ["direct: published without price, price of A differs: 3; price of B differs: 1"], summary.source_warnings
        )
        [germany] = [a for a in run.MAIN_ADAPTERS if a.name == "ocpdb"]
        self.assertIsNotNone(germany.warn_about)
        self.assertIsNotNone(germany.current_rules)

    def test_published_source_with_damaged_history(self):
        published = self.publish()
        (published / "history" / "export.json.gz").write_bytes(gzip.compress(b"broken"))
        with self.assertRaises(PreviousStateError):
            self.next_run("damaged", published, export=_failing_adapter("export"))

    def test_history_of_a_disabled_part_is_not_published_again(self):
        old = [
            point(tariff("0.49"), source="direct", sub_source=part, operator=part, latitude=48.1 + i * 0.01)
            for i, part in enumerate(("on", "off"))
        ]
        previous = self.root / "parts"
        history.save(
            previous / "history" / "direct.json.gz",
            history.History(history.Result(tuple(old), NOW - DAY, NOW - DAY, history.Counts(2, 2))),
        )
        self.descriptions["direct/on"] = self.descriptions["direct"]
        adapter = SourceAdapter("direct", _failing_adapter("direct").fetch, sub_sources=frozenset({"on"}))
        output, summary, _ = self.run_once(
            "disabled", now=NOW, main_adapters=(adapter,), sfoe_adapter=None, previous_dir=previous
        )
        self.assertEqual([], summary.report.errors)
        self.assertEqual(["direct/on"], list(json.loads((output / "index.json").read_bytes())["sources"]))
        saved = history.load(output / "history" / "direct.json.gz")
        self.assertEqual(["on"], [p.sub_source for p in saved.good.points])

    def test_warnings_name_reused_expired_and_missing_sources(self):
        published = self.publish(age=15 * DAY)
        _, summary, _ = self.next_run("reused", published, export=_failing_adapter("export"))
        [warning] = summary.source_warnings
        self.assertEqual([], summary.missing_sources)
        for part in ("export: source failed (RuntimeError: boom)", "using the result of 2026-", "expired"):
            self.assertIn(part, warning)
        _, summary, _ = self.next_run("missing", None, export=_failing_adapter("export"))
        self.assertEqual(
            ["export: not in the dataset, source failed (RuntimeError: boom)"], summary.source_warnings
        )
        self.assertEqual(["export"], summary.missing_sources)

    def run_with_rates(self, name: str, published: Path | None, today: bytes | None):
        def download_rates(directory: Path) -> Path:
            if today is None:
                raise DownloadError("ECB: status 503", 503)
            (directory / "rates.xml").write_bytes(today)
            return directory / "rates.xml"

        with patch.object(run, "download_rates", download_rates):
            output = self.root / name
            summary = run_pipeline(
                output,
                self.root / f"{name}-work",
                now=NOW,
                descriptions=self.descriptions,
                main_adapters=(_adapter("direct", _points("direct")),),
                sfoe_adapter=None,
                previous_dir=published,
            )
        return output, summary

    def test_published_exchange_rates_are_used_if_todays_cannot_be_loaded(self):
        published, summary = self.run_with_rates("rates", None, ECB_XML % b"2026-06-25")
        self.assertEqual([], summary.report.errors)
        output, summary = self.run_with_rates("fallback", published, None)
        self.assertEqual([], summary.report.errors)
        self.assertEqual((published / RATES_FILE).read_bytes(), (output / RATES_FILE).read_bytes())
        self.assertIn("exchange rates of 2026-06-25", summary.source_warnings[0])

        old, _ = self.run_with_rates("old", None, ECB_XML % b"2026-05-01")
        for previous in (old, None):
            with self.subTest(previous=previous), self.assertRaises(DownloadError):
                self.run_with_rates(f"no-rates-{previous is None}", previous, None)

    def test_sources_are_read_at_the_same_time_and_the_order_of_their_end_does_not_matter(self):
        def build(name: str, order: tuple[str, ...]):
            ended = {source: threading.Event() for source in order}

            def adapter(source: str) -> SourceAdapter:
                def fetch(_dir: Path, problems: Counter[str], _now: datetime):
                    # All have to run at once, as each waits for the one that ends before it.
                    before = order.index(source) - 1
                    if before >= 0 and not ended[order[before]].wait(10):
                        raise AssertionError("not read at the same time")
                    problems[f"checked price of {source}"] += 1
                    ended[source].set()
                    if source == "export":
                        raise RuntimeError("boom")
                    return _points(source, 3), NOW

                return SourceAdapter(source, fetch, warn_about="price")

            output, summary, _ = self.run_once(
                name, now=NOW, main_adapters=tuple(map(adapter, ("direct", "export", "register"))), sfoe_adapter=None
            )
            files = {path: (output / path).read_bytes() for path in run._files_below(output)}
            return files, summary.source_warnings, list(summary.source_reasons.items())

        forward = build("forward", ("direct", "export", "register"))
        backward = build("backward", ("register", "export", "direct"))
        self.assertEqual(forward, backward)
        self.assertIn("export: not in the dataset, source failed (RuntimeError: boom)", forward[1])
        self.assertEqual(["direct", "export", "register"], [source for source, _ in forward[2]])
        self.assertIn("history/register.json.gz", forward[0])


class MainTest(unittest.TestCase):
    def main(self, *arguments: str, **pipeline) -> tuple[int, str]:
        with (
            # The tests run in a workflow themselves and must not add to its summary.
            patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}),
            patch.object(run, "run_pipeline", **pipeline),
            patch("sys.stdout", new_callable=io.StringIO) as out,
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            return run.main(["--output", "unused", *arguments]), out.getvalue()

    def test_unknown_source_names_are_rejected_before_the_run(self):
        for option in ("--accept-drop", "--sources"):
            with self.subTest(option), self.assertRaises(SystemExit):
                self.main(option, "germany", side_effect=AssertionError("must not run"))

    def test_only_the_main_dataset_decides_the_exit_code(self):
        summary = run.RunSummary(Report(), Report(errors=["broken\nfile"]), 0, 0, {}, ["ocpdb: source failed"])
        code, out = self.main(return_value=summary)
        self.assertEqual(0, code)
        self.assertEqual("::warning::ocpdb: source failed\n::warning::sfoe: broken file\n", out)
        code, out = self.main(return_value=run.RunSummary(Report(errors=["bad"]), None, 0, 0, {}, []))
        self.assertEqual((1, "::error::main: bad\n"), (code, out))

    def test_missing_sources_are_an_output_of_the_step_if_the_rest_is_published(self):
        for errors, expected in (([], "missing_sources=ocpdb osm\n"), (["bad"], "")):
            summary = run.RunSummary(Report(errors=errors), None, 0, 0, {}, [], ["ocpdb", "osm"])
            with tempfile.TemporaryDirectory() as directory, self.subTest(errors=errors):
                file = Path(directory) / "output"
                file.touch()
                with patch.dict("os.environ", {"GITHUB_OUTPUT": str(file)}):
                    self.assertEqual(len(errors), self.main(return_value=summary)[0])
                self.assertEqual(expected, file.read_text("utf-8"))

    def test_unreadable_previous_state_is_an_error(self):
        code, out = self.main(side_effect=PreviousStateError("no index"))
        self.assertEqual((1, "::error::Nothing published: no index\n"), (code, out))

    def test_swiss_changes_note_does_not_claim_a_combination(self):
        self.assertNotIn("combined", SOURCE_DESCRIPTIONS["sfoe"].changes)


if __name__ == "__main__":
    unittest.main()
