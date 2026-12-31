import gzip
import json
import io
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import threading
import unittest
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from ev_price_data import history, run
from ev_price_data.checks import Report
from ev_price_data.dataset import Licence
from ev_price_data.model import ChargingPoint, TariffUse
from ev_price_data.download import LONGEST_PAUSE_SECONDS, DownloadError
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


def _bash() -> str | None:
    """The shell for the script of the workflow, None if there is none."""
    if os.name != "nt":
        return shutil.which("bash")
    # The one of Git, as the one of Windows needs a Linux installation.
    git = shutil.which("git")
    # Git is in `cmd`, `bin` or `mingw64/bin` below its folder.
    folders = Path(git).parents[1:3] if git else ()
    found = (folder / "bin" / "bash.exe" for folder in folders)
    return next((str(bash) for bash in found if bash.is_file()), None)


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

    def test_url_is_published_and_a_previous_index_without_it_is_used(self):
        self.descriptions["direct"] = replace(self.descriptions["direct"], url="https://example.org/dataset")
        adapters = (_adapter("direct", _points("direct")),)
        previous, _, _ = self.run_once("before", now=NOW - DAY, main_adapters=adapters, sfoe_adapter=None)
        index = json.loads((previous / "index.json").read_bytes())
        del index["sources"]["direct"]["url"]
        (previous / "index.json").write_text(json.dumps(index), encoding="utf-8")

        output, summary, _ = self.run_once(
            "after", now=NOW, main_adapters=(_failing_adapter("direct"),), sfoe_adapter=None, previous_dir=previous
        )
        self.assertEqual([], summary.report.errors)
        index = json.loads((output / "index.json").read_bytes())
        self.assertEqual(1, index["schema"])
        self.assertEqual("https://example.org/dataset", index["sources"]["direct"]["url"])

    def test_prices_expire_after_the_run_however_old_the_data_is(self):
        adapters = (_adapter("direct", _points("direct"), data_time=NOW - 30 * DAY),)
        previous, _, _ = self.run_once("read", now=NOW, main_adapters=adapters, sfoe_adapter=None)
        for days, priced in ((13, 1), (15, 0)):
            with self.subTest(days=days):
                output, _, _ = self.run_once(
                    f"after-{days}",
                    now=NOW + days * DAY,
                    main_adapters=(_failing_adapter("direct"),),
                    sfoe_adapter=None,
                    previous_dir=previous,
                )
                source = json.loads((output / "index.json").read_bytes())["sources"]["direct"]
                self.assertEqual((priced, "2026-06-01T12:00:00Z"), (source["pricedPoints"], source["updated"]))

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


def _current_adapter(name: str, points: list[ChargingPoint]) -> SourceAdapter:
    """Its data is as old as the run."""
    return SourceAdapter(name, lambda _dir, _problems, now: (list(points), now))


def _german_points(count: int, price: str = "0.49", part: str = "datex2_enbw") -> list[ChargingPoint]:
    longitude = 9.0 + run.germany.ENABLED_SUB_SOURCES.index(part) * 0.1
    return [
        point(
            tariff(price),
            source="ocpdb",
            sub_source=part,
            operator=f"DE {i}",
            latitude=49.1 + i * 0.001,
            longitude=longitude,
        )
        for i in range(count)
    ]


def _as_part(part: str, fetch):
    """A way of reading that gives the points of one part, from one that gives those of a whole source."""

    def by_part(directory: Path, problems: Counter[str], now: datetime):
        points, data_time = fetch(directory, problems, now)
        return {part: points}, data_time

    return by_part


class _BuildTest(unittest.TestCase):
    """Builds like the daily workflow, which builds twice: first without reading Germany, then reading only Germany."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.descriptions = {
            **SOURCE_DESCRIPTIONS,
            "direct": SourceDescription("Direct", "Direct Credit", Licence("CC0-1.0")),
            "export": SourceDescription("Export", "Export Credit", Licence("ODbL-1.0")),
        }
        [germany] = [a for a in run.MAIN_ADAPTERS if a.name == "ocpdb"]
        # With one part it behaves like any other source. `PartsTest` has several.
        self.germany = replace(germany, parts=("datex2_enbw",))
        self.names = ("direct", "ocpdb", "export", "sfoe")

        def download_rates(directory: Path) -> Path:
            (directory / "rates.xml").write_bytes(ECB_XML % b"2026-06-30")
            return directory / "rates.xml"

        patcher = patch.object(run, "download_rates", download_rates)
        patcher.start()
        self.addCleanup(patcher.stop)

    def adapters(self, **results) -> dict[str, SourceAdapter]:
        """By name. A result is a list of points, or None for a source that fails."""
        defaults = {
            "direct": _points("direct", 10),
            "ocpdb": _german_points(20),
            "export": _points("export", 10),
            "sfoe": [_swiss()],
        }
        adapters = {}
        for name, points in (defaults | results).items():
            adapter = _failing_adapter(name) if points is None else _current_adapter(name, points)
            if name == "ocpdb":
                adapter = replace(self.germany, fetch=_as_part("datex2_enbw", adapter.fetch))
            adapters[name] = adapter
        return adapters

    def build(
        self, name: str, adapters: dict[str, SourceAdapter], *, now: datetime = NOW, keep=(), read_anyway=(), **kwargs
    ):
        output = self.root / name
        read: list[str] = []

        def recorded(adapter: SourceAdapter) -> SourceAdapter:
            def fetch(directory: Path, problems: Counter[str], run_time: datetime):
                read.append(adapter.name)
                return adapter.fetch(directory, problems, run_time)

            return replace(adapter, fetch=fetch)

        used = [recorded(a) for a in adapters.values()]
        with self.assertLogs("ev_price_data", "INFO") as logs:
            summary = run_pipeline(
                output,
                self.root / f"{name}-work",
                now=now,
                descriptions=self.descriptions,
                main_adapters=tuple(a for a in used if a.name != "sfoe"),
                sfoe_adapter=next((a for a in used if a.name == "sfoe"), None),
                keep=keep,
                **kwargs,
            )
        self.assertEqual(sorted(set(adapters) - set(keep) | set(read_anyway)), sorted(read))
        return output, summary, logs.output

    def two_builds(self, name: str, adapters: dict[str, SourceAdapter], published: Path | None, **kwargs):
        with _server(published or self.root / "nothing"):
            first = self.build(f"{name}-first", adapters, keep=("ocpdb",), previous_url=URL, **kwargs)
        others = tuple(n for n in self.names if n != "ocpdb")
        second = self.build(f"{name}-second", adapters, keep=others, previous_dir=first[0], **kwargs)
        return first, second

    def files(self, output: Path) -> dict[str, bytes]:
        return {path: (output / path).read_bytes() for path in run._files_below(output)}

    def index(self, output: Path, part: str = "") -> dict:
        return json.loads((output / part / "index.json").read_bytes())


class KeepTest(_BuildTest):
    def test_two_builds_write_the_same_files_as_one(self):
        published, _, _ = self.build("published", self.adapters(), now=NOW - DAY)
        old, _, _ = self.build("old", self.adapters(), now=NOW - 13 * DAY - 23 * timedelta(hours=1))
        expired, _, _ = self.build("expired-state", self.adapters(), now=NOW - 15 * DAY)
        changed = {"direct": _points("direct", 11), "ocpdb": _german_points(22, "0.59")}
        for name, previous, results in (
            ("first-ever", None, {}),
            ("first-ever-failing", None, {"export": None, "ocpdb": None}),
            ("all-new", published, changed),
            ("failing", published, {"export": None, "sfoe": None}),
            ("germany-failing", published, changed | {"ocpdb": None}),
            ("drops", published, {"export": _points("export", 2), "ocpdb": _german_points(2)}),
            ("almost-expired", old, {"direct": None, "ocpdb": None}),
            ("expired", expired, {"export": None, "ocpdb": None}),
        ):
            with self.subTest(name):
                adapters = self.adapters(**results)
                with _server(previous or self.root / "nothing"):
                    normal, expected, _ = self.build(f"{name}-normal", adapters, previous_url=URL)
                _, (output, summary, _) = self.two_builds(name, adapters, previous)
                self.assertEqual([], expected.report.errors)
                self.assertEqual([], summary.report.errors)
                self.assertEqual(self.files(normal), self.files(output))
                self.assertIn(RATES_FILE, self.files(output))
                self.assertEqual(expected.missing_sources, summary.missing_sources)

    def test_kept_source_is_published_from_its_history_without_a_warning(self):
        published, _, _ = self.build("published", self.adapters(), now=NOW - DAY)
        output, summary, _ = self.build("kept", self.adapters(), keep=self.names[:3], previous_dir=published)
        self.assertEqual([], summary.report.errors)
        self.assertEqual([], summary.source_warnings)
        self.assertEqual(
            {"direct": "kept", "ocpdb/datex2_enbw": "kept", "export": "kept", "sfoe": "new result"},
            summary.source_reasons,
        )
        self.assertEqual("2026-06-30T12:00:00Z", self.index(output)["sources"]["direct"]["updated"])
        for name in ("direct", "ocpdb/datex2_enbw", "export"):
            self.assertEqual(
                (published / "history" / f"{name}.json.gz").read_bytes(),
                (output / "history" / f"{name}.json.gz").read_bytes(),
            )

    def test_kept_source_without_history_is_missing_without_a_warning(self):
        output, summary, logs = self.build("first", self.adapters(), keep=("ocpdb",))
        self.assertEqual([], summary.report.errors)
        self.assertEqual(["ocpdb/datex2_enbw"], summary.missing_sources)
        self.assertEqual([], summary.source_warnings)
        self.assertTrue(any("no earlier result to keep" in line for line in logs))
        self.assertFalse((output / "history" / "ocpdb").exists())

    def test_kept_source_expires_after_14_days(self):
        published, _, _ = self.build("published", self.adapters(), now=NOW - 15 * DAY)
        output, summary, _ = self.build("kept", self.adapters(), keep=("ocpdb",), previous_dir=published)
        self.assertEqual([], summary.report.errors)
        self.assertEqual(0, self.index(output)["sources"]["ocpdb/datex2_enbw"]["pricedPoints"])
        self.assertEqual(
            ["ocpdb/datex2_enbw: kept, using the result of 2026-06-16, which has expired and is published without prices"],
            [w for w in summary.source_warnings if w.startswith("ocpdb")],
        )

    def without_german_history(self, name: str, kind: str) -> Path:
        published, _, _ = self.build(name, self.adapters(), now=NOW - DAY)
        file = published / "history" / "ocpdb" / "datex2_enbw.json.gz"
        if kind == "damaged":
            file.write_bytes(gzip.compress(b"broken"))
        else:
            file.unlink()
        return published

    def test_published_source_without_usable_history_is_read_although_it_is_kept(self):
        for kind, problem in (("missing", "history is missing"), ("damaged", "history is unusable")):
            with self.subTest(kind):
                published = self.without_german_history(f"published-{kind}", kind)
                with _server(published):
                    normal, _, _ = self.build(f"{kind}-normal", self.adapters(), previous_url=URL)
                    # `build` checks that exactly the sources not in `keep` are read.
                    output, summary, logs = self.build(
                        f"{kind}-kept", self.adapters(), keep=("ocpdb",), read_anyway=("ocpdb",), previous_url=URL
                    )
                self.assertEqual([], summary.report.errors)
                self.assertEqual("first result", summary.source_reasons["ocpdb/datex2_enbw"])
                [warning] = summary.source_warnings
                self.assertIn(f"ocpdb/datex2_enbw is published, but its {problem}", warning)
                self.assertTrue(any("so it is read" in line for line in logs))
                self.assertEqual(self.files(normal), self.files(output))

    def test_published_source_without_usable_history_keeps_its_protection(self):
        published = self.without_german_history("published", "missing")
        before = self.files(published)
        fewer = self.adapters(ocpdb=_german_points(2))
        for name, adapters in (("fewer", fewer), ("failing", self.adapters(ocpdb=None))):
            with self.subTest(name), _server(published), self.assertRaises(PreviousStateError):
                self.build(name, adapters, keep=("ocpdb",), read_anyway=("ocpdb",), previous_url=URL)
        self.assertEqual(before, self.files(published))
        with _server(published):
            output, _, _ = self.build(
                "accepted", fewer, keep=("ocpdb",), read_anyway=("ocpdb",), previous_url=URL, accept_drop=("ocpdb",)
            )
        self.assertEqual(2, self.index(output)["sources"]["ocpdb/datex2_enbw"]["points"])

    def test_history_that_cannot_be_downloaded_ends_the_run(self):
        published, _, _ = self.build("published", self.adapters(), now=NOW - DAY)
        with _server(published, {"history/ocpdb/datex2_enbw.json.gz": 503}), self.assertRaises(PreviousStateError):
            self.build("503", self.adapters(), keep=("ocpdb",), previous_url=URL)

    def test_kept_swiss_source_is_read_if_its_state_cannot_be_downloaded(self):
        published, _, _ = self.build("published", self.adapters(), now=NOW - DAY)
        for rel in ("sfoe/index.json", "sfoe/history/sfoe.json.gz"):
            with self.subTest(rel), _server(published, {rel: 503}):
                output, summary, _ = self.build(
                    f"503-{rel[5]}", self.adapters(), keep=("sfoe",), read_anyway=("sfoe",), previous_url=URL
                )
                self.assertEqual("new result", summary.source_reasons["sfoe"].replace("first", "new"))
                self.assertTrue((output / "sfoe" / "index.json").exists())

    def test_germany_failing_later_keeps_its_old_data_and_the_new_data_of_the_others(self):
        published, _, _ = self.build("published", self.adapters(), now=NOW - DAY)
        adapters = self.adapters(direct=_points("direct", 11), ocpdb=None)
        _, (output, summary, _) = self.two_builds("failing", adapters, published)
        sources = self.index(output)["sources"]
        self.assertEqual((11, "2026-07-01T12:00:00Z"), (sources["direct"]["points"], sources["direct"]["updated"]))
        germany = sources["ocpdb/datex2_enbw"]
        self.assertEqual((20, "2026-06-30T12:00:00Z"), (germany["points"], germany["updated"]))
        [warning] = summary.source_warnings
        self.assertIn("ocpdb/datex2_enbw: source failed", warning)

    def test_swiss_dataset_survives_the_second_build(self):
        published, _, _ = self.build("published", self.adapters(), now=NOW - DAY)
        check = run.check_dataset

        def fail_new_swiss(directory: Path, *args, **kwargs) -> Report:
            report = check(directory, *args, **kwargs)
            if directory.name == "sfoe" and directory.parent.name.endswith("first"):
                report.errors.append("dataset: broken")
            return report

        (first, _, _), (second, _, _) = self.two_builds("fine", self.adapters(), published)
        self.assertEqual(self.files(first / "sfoe"), self.files(second / "sfoe"))
        with patch.object(run, "check_dataset", fail_new_swiss):
            (first, _, _), (second, summary, _) = self.two_builds("left-out", self.adapters(), published)
        self.assertFalse((first / "sfoe" / "index.json").exists())
        assert summary.sfoe_report is not None
        self.assertEqual([], summary.sfoe_report.errors)
        self.assertEqual("2026-06-30T12:00:00Z", self.index(second, "sfoe")["sources"]["sfoe"]["updated"])

    def test_accepted_drops_in_both_builds(self):
        published, _, _ = self.build("published", self.adapters(), now=NOW - DAY)
        adapters = self.adapters(direct=_points("direct", 2), ocpdb=_german_points(2))
        for accept in (("all",), ("direct", "ocpdb")):
            with self.subTest(accept=accept):
                (_, first, _), (output, second, _) = self.two_builds(accept[0], adapters, published, accept_drop=accept)
                self.assertEqual([], first.report.errors)
                self.assertEqual([], second.report.errors)
                self.assertEqual((8, 18), (first.accepted_loss, second.accepted_loss))
                # The sites of "direct" are also sites of "export".
                self.assertEqual(12, self.index(output)["sites"])

    @unittest.skipIf(_bash() is None, "no bash")
    def test_the_workflow_reads_each_source_in_one_build_and_a_failed_one_of_openstreetmap_again(self):
        workflow = (Path(__file__).parent.parent / ".github" / "workflows" / "daily.yml").read_text("utf-8")
        self.assertIn("FAILED: ${{ steps.first_build.outputs.failed_sources }}", workflow)
        every = {a.name for a in (*run.MAIN_ADAPTERS, run.SFOE_ADAPTER)}
        [first] = re.findall(r"--keep (\w[\w,]*)", workflow.split("- name: Build and validate dataset with Germany")[0])
        self.assertEqual("ocpdb", first)
        step = workflow.split("- name: Build and validate dataset with Germany")[1]
        script = textwrap.dedent(step.split("        run: |\n")[1].split("\n\n")[0])
        command = 'python -B -m ev_price_data.run "${args[@]}"'
        self.assertIn(command, script)
        script = script.replace(command, """printf '%s\\n' "${args[@]}\"""")
        for failed, again in (
            ("", set()),
            ("ndw sfoe", set()),
            ("osm", {"osm"}),
            ("ndw osm_cz", {"osm_cz"}),
            ("osm osm_cz", {"osm", "osm_cz"}),
            ("osm_cz ndw osm", {"osm", "osm_cz"}),
        ):
            with self.subTest(failed=failed):
                environment = os.environ | {"FAILED": failed, "ACCEPT_DROP": ""}
                result = subprocess.run(
                    [_bash(), "-e", "-c", script], env=environment, capture_output=True, text=True, check=True
                )
                arguments = result.stdout.split()
                options = {o: set(v.split(",")) for o, v in zip(arguments, arguments[1:]) if o.startswith("--")}
                kept, patient = options["--keep"], options.get("--patient", set())
                self.assertEqual(again, patient)
                # Each source is read in exactly one of the builds, those asked again also in the second.
                self.assertEqual(every - {first} - again, kept)

    def test_the_workflow_builds_a_second_time_only_if_something_was_kept(self):
        workflow = (Path(__file__).parent.parent / ".github" / "workflows" / "daily.yml").read_text("utf-8")
        steps = re.split(r"\n      (?=- |#)", workflow)
        steps = {step.split("\n")[0].removeprefix("- name: "): step for step in steps if step.startswith("- name: ")}
        names = [
            "Build and validate the first publication",
            "Upload the first Pages artifact",
            "Deploy the first publication to GitHub Pages",
            "Build and validate dataset with Germany",
            "Upload Pages artifact",
            "Deploy to GitHub Pages",
            "Fail if a source is missing",
        ]
        self.assertEqual(names, [name for name in steps if name in names])
        condition = "if: ${{ steps.first_build.outputs.kept_sources != '' }}"
        for name in names[:-1]:
            with self.subTest(name):
                self.assertEqual(name in names[3:], condition in steps[name])
        self.assertIn("--previous-dir public-first ", steps[names[3]])
        self.assertIn(
            "steps.build.outcome == 'skipped' && steps.first_build.outputs.missing_sources"
            " || steps.build.outputs.missing_sources",
            steps[names[-1]],
        )


class PartsTest(_BuildTest):
    """Germany consists of parts, each with a last good result of its own."""

    big, other, tiny = PARTS = ("datex2_chargecloud", "datex2_enbw", "datex2_inergia")
    SIZES = {big: 40, other: 30, tiny: 5}

    def setUp(self):
        super().setUp()
        self.germany = replace(self.germany, parts=self.PARTS)

    def german(self, price: str = "0.49", **results) -> dict[str, SourceAdapter]:
        """All adapters. `results` has the number of points of a part (`big`, `other`, `tiny`), or None if it fails."""
        sizes = self.SIZES | {getattr(self, name): size for name, size in results.items()}

        def fetch(_directory: Path, _problems: Counter[str], now: datetime):
            return {
                part: RuntimeError("boom") if size is None else _german_points(size, price, part)
                for part, size in sizes.items()
            }, now

        return self.adapters() | {"ocpdb": replace(self.germany, fetch=fetch)}

    def parts(self, output: Path) -> dict[str, tuple[int, int, str]]:
        """Points, points with a price and day of the data of each part that is published."""
        return {
            key.partition("/")[2]: (s["points"], s["pricedPoints"], s["updated"][:10])
            for key, s in self.index(output)["sources"].items()
            if key.startswith("ocpdb/")
        }

    def unit_names(self, *parts: str) -> list[str]:
        return [f"ocpdb/{part}" for part in parts]

    def published(self, **kwargs) -> Path:
        return self.build("published", self.german(), now=NOW - kwargs.pop("age", DAY), **kwargs)[0]

    def test_part_that_fails_keeps_its_own_data(self):
        published = self.published()
        output, summary, _ = self.build("failing", self.german("0.59", other=None, tiny=6), previous_dir=published)
        self.assertEqual([], summary.report.errors)
        self.assertEqual(
            {self.big: (40, 40, "2026-07-01"), self.other: (30, 30, "2026-06-30"), self.tiny: (6, 6, "2026-07-01")},
            self.parts(output),
        )
        self.assertEqual([], summary.missing_sources)
        [warning] = summary.source_warnings
        self.assertEqual(
            "ocpdb/datex2_enbw: source failed (RuntimeError: boom), using the result of 2026-06-30", warning
        )

        # Another one fails in the next run.
        output, summary, _ = self.build(
            "next", self.german(big=None), previous_dir=output, now=NOW + DAY
        )
        self.assertEqual(["2026-07-01", "2026-07-02", "2026-07-02"], [p[2] for p in self.parts(output).values()])
        self.assertEqual(["source failed", "new result", "new result"], self.reasons(summary))

    def reasons(self, summary) -> list[str]:
        return [summary.source_reasons[name] for name in self.unit_names(*self.PARTS)]

    def test_all_parts_failing_give_one_warning(self):
        published = self.published()
        adapters = self.adapters(ocpdb=None)
        output, summary, _ = self.build("failing", adapters, previous_dir=published)
        self.assertEqual(self.parts(published), self.parts(output))
        [warning] = summary.source_warnings
        self.assertTrue(warning.startswith(", ".join(self.unit_names(*self.PARTS)) + ": source failed ("), warning)

    def test_part_without_any_result_is_missing(self):
        output, summary, _ = self.build("first", self.german(other=None))
        self.assertEqual([], summary.report.errors)
        self.assertEqual(self.unit_names(self.other), summary.missing_sources)
        self.assertEqual([self.big, self.tiny], list(self.parts(output)))
        self.assertEqual(
            ["ocpdb/datex2_enbw: not in the dataset, source failed (RuntimeError: boom)"], summary.source_warnings
        )

    def test_only_the_part_that_failed_for_14_days_expires(self):
        state = self.published(age=15 * DAY)
        state, _, _ = self.build("later", self.german(other=None), previous_dir=state, now=NOW - DAY)
        self.assertEqual((30, 30, "2026-06-16"), self.parts(state)[self.other])
        output, summary, _ = self.build("expired", self.german(other=None, tiny=None), previous_dir=state)
        self.assertEqual((30, 0, "2026-06-16"), self.parts(output)[self.other])
        self.assertEqual((5, 5, "2026-06-30"), self.parts(output)[self.tiny])
        self.assertEqual(["ocpdb/datex2_enbw"], [w.partition(":")[0] for w in summary.source_warnings if "expired" in w])

    def test_only_the_part_that_dropped_keeps_its_old_data(self):
        published = self.published()
        adapters = self.german(other=10, tiny=3)
        output, summary, _ = self.build("dropped", adapters, previous_dir=published)
        self.assertEqual(["new result", "new result is more than 30% lower", "new result"], self.reasons(summary))
        self.assertEqual([40, 30, 3], [p[0] for p in self.parts(output).values()])
        self.assertIsNotNone(history.load(output / "history" / "ocpdb" / "datex2_enbw.json.gz").drop)

        output, summary, _ = self.build("accepted", adapters, previous_dir=published, accept_drop=("ocpdb",))
        self.assertEqual([], summary.report.errors)
        self.assertEqual([40, 10, 3], [p[0] for p in self.parts(output).values()])
        self.assertEqual(20, summary.accepted_loss)

    def test_part_without_points_keeps_its_old_data(self):
        output, summary, _ = self.build("empty", self.german(tiny=0), previous_dir=self.published())
        self.assertEqual(["new result", "new result", "new result is empty"], self.reasons(summary))
        self.assertEqual(5, self.parts(output)[self.tiny][0])

    def test_damaged_history_of_one_part(self):
        published = self.published()
        (published / "history" / "ocpdb" / "datex2_enbw.json.gz").write_bytes(gzip.compress(b"broken"))
        # The others do not need a new result, this one does.
        output, summary, _ = self.build("others", self.german(big=None, tiny=None), previous_dir=published)
        self.assertEqual(["source failed", "first result", "source failed"], self.reasons(summary))
        self.assertTrue(any("ocpdb/datex2_enbw is published, but its history is unusable" in w for w in summary.source_warnings))
        for name, size in (("failed", None), ("lower", 10)):
            with self.subTest(name), self.assertRaisesRegex(PreviousStateError, "ocpdb/datex2_enbw.*drop of ocpdb"):
                self.build(name, self.german(other=size), previous_dir=published)
        # Keeping would lose it, so all parts are read.
        output, summary, _ = self.build(
            "kept", self.german(), keep=("ocpdb",), read_anyway=("ocpdb",), previous_dir=published
        )
        self.assertNotIn("kept", self.reasons(summary))
        self.assertEqual([40, 30, 5], [p[0] for p in self.parts(output).values()])

    def test_two_builds_with_parts(self):
        published = self.published()
        (first, before, _), (second, summary, _) = self.two_builds("parts", self.german(other=None), published)
        self.assertEqual(["kept"] * 3, self.reasons(before))
        self.assertEqual({"2026-06-30"}, {p[2] for p in self.parts(first).values()})
        self.assertEqual(["2026-07-01", "2026-06-30", "2026-07-01"], [p[2] for p in self.parts(second).values()])
        self.assertEqual([], summary.missing_sources)

    def published_with_one_history(self, *, age: timedelta = DAY, tiny: int = 5) -> Path:
        """As earlier versions published: one history of all parts, here with a rejected series."""
        points = [
            p
            for part, size in (self.SIZES | {self.tiny: tiny}).items()
            for p in _german_points(size, part=part)
        ]
        whole = replace(_current_adapter("ocpdb", points), current_rules=self.germany.current_rules)
        published = self.build("one-history", self.adapters() | {"ocpdb": whole}, now=NOW - age)[0]
        path = published / "history" / "ocpdb.json.gz"
        saved = history.load(path)
        history.save(path, replace(saved, drop=history.Drop(NOW - age, history.Counts(1, 1), 3)))
        return published

    def part_history(self, output: Path, part: str) -> history.History | None:
        return history.load(output / "history" / "ocpdb" / f"{part}.json.gz")

    def test_parts_are_kept_from_the_history_of_the_whole_source(self):
        published = self.published_with_one_history(tiny=0)
        requested: list[str] = []
        with _server(published):
            serve = run.download

            def recorded(url: str, target: Path, **options) -> None:
                requested.append(url.removeprefix(URL + "/"))
                serve(url, target, **options)

            with patch.object(run, "download", recorded):
                first, summary, _ = self.build("first", self.german(), keep=("ocpdb",), previous_url=URL)
        self.assertEqual([], summary.report.errors)
        self.assertEqual({self.big: (40, 40, "2026-06-30"), self.other: (30, 30, "2026-06-30")}, self.parts(first))
        self.assertEqual(["kept"] * 2, self.reasons(summary)[:2])
        self.assertEqual(self.unit_names(self.tiny), summary.missing_sources)
        self.assertEqual(1, requested.count("history/ocpdb.json.gz"))
        self.assertFalse((first / "history" / "ocpdb.json.gz").exists())
        self.assertIsNone(self.part_history(first, self.tiny))
        for part, size in ((self.big, 40), (self.other, 30)):
            saved = self.part_history(first, part)
            self.assertEqual((size, NOW - DAY, None), (len(saved.good.points), saved.good.run_time, saved.drop))
            self.assertEqual(history.Counts(size, size), saved.good.counts)

        others = tuple(n for n in self.names if n != "ocpdb")
        second, summary, _ = self.build("second", self.german(other=None), keep=others, previous_dir=first)
        self.assertEqual([], summary.report.errors)
        self.assertEqual(["new result", "source failed", "first result"], self.reasons(summary))
        self.assertEqual(
            {self.big: (40, 40, "2026-07-01"), self.other: (30, 30, "2026-06-30"), self.tiny: (5, 5, "2026-07-01")},
            self.parts(second),
        )

    def test_part_from_the_history_of_the_whole_source_expires_after_its_run(self):
        published = self.published_with_one_history(age=13 * DAY)
        first, _, _ = self.build("first", self.german(), keep=("ocpdb",), previous_dir=published)
        self.assertEqual((30, 30, "2026-06-18"), self.parts(first)[self.other])
        output, summary, _ = self.build("later", self.german(other=None), previous_dir=first, now=NOW + 2 * DAY)
        self.assertEqual([], summary.report.errors)
        self.assertEqual((30, 0, "2026-06-18"), self.parts(output)[self.other])

    def test_damaged_history_of_a_part_is_not_replaced_by_that_of_the_whole_source(self):
        published = self.published_with_one_history()
        path = published / "history" / "ocpdb" / "datex2_enbw.json.gz"
        path.parent.mkdir()
        path.write_bytes(gzip.compress(b"broken"))
        with self.assertRaisesRegex(PreviousStateError, "ocpdb/datex2_enbw.*unusable.*datex2_enbw.json.gz"):
            self.build("failed", self.german(other=None), previous_dir=published)

    def test_damaged_history_of_the_whole_source(self):
        published = self.published_with_one_history()
        (published / "history" / "ocpdb.json.gz").write_bytes(gzip.compress(b"broken"))
        with self.assertRaisesRegex(PreviousStateError, "unusable.*ocpdb.json.gz"):
            self.build("failed", self.german(other=None), previous_dir=published)

    def test_history_of_a_part_goes_before_that_of_the_whole_source(self):
        published = self.published(age=2 * DAY)
        old = self.published_with_one_history()
        (published / "history" / "ocpdb.json.gz").write_bytes((old / "history" / "ocpdb.json.gz").read_bytes())
        output, _, _ = self.build("failing", self.german(other=None), previous_dir=published)
        self.assertEqual((30, 30, "2026-06-29"), self.parts(output)[self.other])

    def test_two_builds_without_german_data_before(self):
        for name, published in (("nothing", None), ("others", self.build("no-germany", self.adapters_without_germany())[0])):
            with self.subTest(name):
                (first, before, _), (second, summary, _) = self.two_builds(name, self.german(other=None), published)
                self.assertEqual(["kept"] * 3, self.reasons(before))
                self.assertEqual(self.unit_names(*self.PARTS), before.missing_sources)
                self.assertEqual([], before.source_warnings)
                self.assertEqual({}, self.parts(first))
                self.assertEqual([self.big, self.tiny], list(self.parts(second)))
                self.assertEqual(self.unit_names(self.other), summary.missing_sources)

    def adapters_without_germany(self) -> dict[str, SourceAdapter]:
        return {name: adapter for name, adapter in self.adapters().items() if name != "ocpdb"}

    def test_german_pages_that_are_not_complete_are_not_read(self):
        [germany] = [a for a in run.MAIN_ADAPTERS if a.name == "ocpdb"]
        self.assertEqual(run.germany.ENABLED_SUB_SOURCES, germany.parts)
        files = {name: self.root / f"{name}.json" for name in ("tariffs", "associations", "good")}
        for file in files.values():
            file.write_text(json.dumps({"items": []}), encoding="utf-8")
        locations = {"a": [files["good"]], "b": DownloadError("late"), "c": [self.root / "deleted.json"]}
        with patch.object(
            run.germany, "download_files", return_value=([files["tariffs"]], [files["associations"]], locations)
        ):
            parts, data_time = germany.fetch(self.root, Counter(), NOW)
        self.assertEqual(NOW, data_time)
        self.assertEqual([], parts["a"])
        self.assertIs(locations["b"], parts["b"])
        self.assertIsInstance(parts["c"], FileNotFoundError)


class GermanSourcesTest(_BuildTest):
    """OCPDB, the export that stands in for it, and the register, with the adapters of the pipeline."""

    PART, CPO = "datex2_enbw", "mob-enbwag"

    def setUp(self):
        super().setUp()
        self.descriptions = dict(SOURCE_DESCRIPTIONS)
        self.real = {a.name: a for a in run.MAIN_ADAPTERS}

    def chargers(self, source: str, numbers, *tariffs, **fields) -> list[ChargingPoint]:
        """Charger `n` is 1 km north of charger `n - 1`, and has the same ID in every source."""
        return [
            point(
                *tariffs,
                source=source,
                evse_id=None if source == "bnetza" else f"DE*EXA*E{n}",
                operator=f"DE {n}",
                latitude=49.1 + n * 0.01,
                longitude=9.0,
                **fields,
            )
            for n in numbers
        ]

    def german_sources(self, ocpdb=range(9), export=range(10), register=range(12)) -> dict[str, SourceAdapter]:
        """The numbers of the chargers that each source has. None for one that fails."""
        results = {
            "ocpdb": None if ocpdb is None else self.chargers("ocpdb", ocpdb, tariff("0.49"), sub_source=self.PART),
            "charging_export_de": None
            if export is None
            else self.chargers("charging_export_de", export, tariff("0.59"), sub_source=self.CPO),
            "bnetza": None if register is None else self.chargers("bnetza", register),
        }
        adapters = {}
        for name, points in results.items():
            fetch = (_failing_adapter(name) if points is None else _current_adapter(name, points)).fetch
            if part := {"ocpdb": self.PART, "charging_export_de": self.CPO}.get(name):
                adapters[name] = replace(self.real[name], parts=(part,), fetch=_as_part(part, fetch))
            else:
                adapters[name] = replace(self.real[name], fetch=fetch)
        return adapters

    def counts(self, output: Path) -> dict[str, tuple[int, int]]:
        return {key: (s["points"], s["pricedPoints"]) for key, s in self.index(output)["sources"].items()}

    def first_build(self) -> Path:
        output, summary, _ = self.build("first", self.german_sources(), keep=("ocpdb",))
        self.assertEqual([], summary.report.errors)
        self.assertEqual({"charging_export_de/mob-enbwag": (10, 10), "bnetza": (2, 0)}, self.counts(output))
        self.assertEqual([f"ocpdb/{self.PART}"], summary.missing_sources)
        return output

    def second_build(self) -> Path:
        output, summary, _ = self.build(
            "second", self.german_sources(), keep=("charging_export_de", "bnetza"), previous_dir=self.first_build()
        )
        self.assertEqual([], summary.report.errors)
        self.assertEqual([], summary.missing_sources)
        self.assertEqual([], summary.source_warnings)
        self.assertEqual(0, summary.accepted_loss)
        self.assertEqual(
            {f"ocpdb/{self.PART}": (9, 9), "charging_export_de/mob-enbwag": (1, 1), "bnetza": (2, 0)},
            self.counts(output),
        )
        return output

    def test_registration(self):
        names = [a.name for a in run.MAIN_ADAPTERS]
        self.assertEqual(names.index("ocpdb") + 1, names.index("charging_export_de"))
        self.assertEqual("bnetza", names[-1])
        self.assertEqual(run.germany_export.ALLOWED_CPOS, self.real["charging_export_de"].parts)
        self.assertEqual({"mob-echs"}, self.real["charging_export_de"].lookup_parts)
        self.assertIs(run.germany_export.with_current_rules, self.real["charging_export_de"].current_rules)
        self.assertIs(run.france.with_current_rules, self.real["qualicharge"].current_rules)
        self.assertEqual(
            {"bnetza"}, {a.name for a in run.MAIN_ADAPTERS if a.covered_by_unpriced and a.is_register}
        )

    def test_licences_and_credits(self):
        feeds = run.germany_export.FEEDS
        published = {f"charging_export_de/{cpo}" for cpo, feed in feeds.items() if not feed.lookup_only}
        self.assertEqual(published, {key for key in SOURCE_DESCRIPTIONS if key.startswith("charging_export_de/")})
        for cpo, part in (("mob-enbwag", "enbw"), ("mob-echs", "e_clearing_net")):
            with self.subTest(cpo):
                direct = SOURCE_DESCRIPTIONS[f"ocpdb/datex2_{part}"]
                export = SOURCE_DESCRIPTIONS.get(f"charging_export_de/{cpo}", direct)
                self.assertEqual(feeds[cpo].licence, direct.licence.name)
                self.assertEqual(feeds[cpo].licence, export.licence.name)
                self.assertIn("jeroentrappers/charging", export.credit)
                self.assertIn("Mobilithek", export.changes)
                self.assertIn("https://charging.appmire.be, ODbL-1.0", export.changes)
                self.assertNotIn("Belgian", export.changes)
        self.assertIn("© the respective charge point operators", direct.changes)
        self.assertIn("MobiData BW OCPDB", direct.changes)
        self.assertIn("A blocking fee can be missing.", direct.changes)
        register = SOURCE_DESCRIPTIONS["bnetza"]
        self.assertEqual(("Bundesnetzagentur.de", "CC-BY-4.0"), (register.credit, register.licence.name))
        self.assertIn(run.bnetza.PAGE_URL, register.changes)

    def test_links_and_credits_of_the_sources(self):
        for key, description in SOURCE_DESCRIPTIONS.items():
            with self.subTest(key):
                self.assertRegex(description.url or "", "^https://")
        for key in ("osm", "osm_cz"):
            self.assertEqual("© OpenStreetMap contributors", SOURCE_DESCRIPTIONS[key].credit)
        self.assertIn("Ladestationen für Elektroautos", SOURCE_DESCRIPTIONS["sfoe"].credit)
        self.assertIn("https://www.govdata.de/dl-de/by-2-0", SOURCE_DESCRIPTIONS["ocpdb/datex2_enbw"].changes)

    def test_data_time_of_france_is_that_of_its_files(self):
        dated = datetime(2026, 6, 30, tzinfo=UTC)
        files = Path("points.csv"), Path("tariffs.csv")
        with (
            patch.object(run.france, "download_files", return_value=files),
            patch.object(run.france, "read_points", return_value=iter(())),
            patch.object(run.france, "data_time", return_value=dated) as data_time,
        ):
            self.assertEqual(([], dated), run._fetch_france(self.root, Counter(), NOW))
        data_time.assert_called_once_with(*files, NOW)

    def test_finland(self):
        description = SOURCE_DESCRIPTIONS["fintraffic"]
        self.assertEqual("Fintraffic / digitraffic.fi", description.credit)
        self.assertEqual("CC-BY-4.0", description.licence.name)
        self.assertIn("marks for ad-hoc payment", description.changes)
        files = Path("locations.json"), Path("tariffs.json")
        dated = datetime(2026, 6, 30, tzinfo=UTC)
        with (
            patch.object(run.finland, "download_files", return_value=files),
            patch.object(run.finland, "read_points", return_value=iter(())),
            patch.object(run.finland, "data_time", return_value=dated) as data_time,
        ):
            self.assertEqual(([], dated), self.real["fintraffic"].fetch(self.root, Counter(), NOW))
        data_time.assert_called_once_with(*files)

    def test_finland_failing_affects_no_other_country(self):
        def sources(price: str, finland_fails: bool) -> dict[str, SourceAdapter]:
            finnish = point(
                tariff("0.49", use=TariffUse.AD_HOC),
                source="fintraffic",
                country="FI",
                time_zone="Europe/Helsinki",
                evse_id="FI*EXA*E1",
                latitude=60.17,
                longitude=24.94,
            )
            dutch = point(tariff(price), source="ndw", country="NL", latitude=52.09, longitude=5.12)
            fetch = (_failing_adapter("fintraffic") if finland_fails else _adapter("fintraffic", [finnish])).fetch
            return {
                "ndw": replace(self.real["ndw"], fetch=_adapter("ndw", [dutch]).fetch),
                "fintraffic": replace(self.real["fintraffic"], fetch=fetch),
            }

        before, _, _ = self.build("before", sources("0.49", False))
        after, summary, _ = self.build("after", sources("0.59", True), previous_dir=before)
        self.assertEqual([], summary.report.errors)
        self.assertEqual([], summary.missing_sources)
        self.assertEqual({"ndw": "new result", "fintraffic": "source failed"}, summary.source_reasons)
        self.assertEqual({"ndw": (1, 1), "fintraffic": (1, 1)}, self.counts(after))
        tiles = "".join(f.read_text("utf-8") for f in (after / "all").rglob("*.json"))
        self.assertIn("590000", tiles)
        self.assertIn("490000", tiles)

    def assert_listed_source(self, description: SourceDescription, credit: str) -> None:
        self.assertEqual(credit, description.credit)
        self.assertEqual("CC-BY-4.0", description.licence.name)
        self.assertIn("Prices were converted to include VAT", description.changes)
        self.assertIn("Only operators whose prices were compared", description.changes)

    def test_ireland(self):
        self.assert_listed_source(SOURCE_DESCRIPTIONS["tii"], "Transport Infrastructure Ireland (TII), data.gov.ie")
        files = Path("locations.json"), Path("tariffs.json")
        dated = datetime(2026, 6, 30, tzinfo=UTC)
        with (
            patch.object(run.tii, "download_files", return_value=files),
            patch.object(run.tii, "read_points", return_value=iter(())),
            patch.object(run.tii, "data_time", return_value=dated) as data_time,
        ):
            self.assertEqual(([], dated), self.real["tii"].fetch(self.root, Counter(), NOW))
        data_time.assert_called_once_with(*files)

    def test_lithuania(self):
        self.assert_listed_source(SOURCE_DESCRIPTIONS["vialietuva"], "AB Via Lietuva, ev.vialietuva.lt")
        files = [Path("locations-0.json")], Path("tariffs.json")
        dated = datetime(2026, 6, 30, tzinfo=UTC)
        with (
            patch.object(run.vialietuva, "download_files", return_value=files),
            patch.object(run.vialietuva, "read_points", return_value=iter(())),
            patch.object(run.vialietuva, "data_time", return_value=dated) as data_time,
        ):
            self.assertEqual(([], dated), self.real["vialietuva"].fetch(self.root, Counter(), NOW))
        data_time.assert_called_once_with(*files, NOW)

    def test_a_failing_source_of_ireland_or_lithuania_affects_no_other_country(self):
        places = {
            "ndw": ("NL", "Europe/Amsterdam", 52.09, 5.12),
            "tii": ("IE", "Europe/Dublin", 53.35, -6.26),
            "vialietuva": ("LT", "Europe/Vilnius", 54.69, 25.28),
        }

        def sources(price: str, failing: str | None) -> dict[str, SourceAdapter]:
            adapters = {}
            for name, (country, time_zone, latitude, longitude) in places.items():
                charger = point(
                    tariff(price),
                    source=name,
                    country=country,
                    time_zone=time_zone,
                    latitude=latitude,
                    longitude=longitude,
                )
                fetch = (_failing_adapter(name) if name == failing else _adapter(name, [charger])).fetch
                adapters[name] = replace(self.real[name], fetch=fetch)
            return adapters

        before, _, _ = self.build("before", sources("0.49", None))
        for failing in ("tii", "vialietuva"):
            with self.subTest(failing):
                after, summary, _ = self.build(f"after-{failing}", sources("0.59", failing), previous_dir=before)
                self.assertEqual([], summary.report.errors)
                self.assertEqual([], summary.missing_sources)
                expected = {name: "source failed" if name == failing else "new result" for name in places}
                self.assertEqual(expected, summary.source_reasons)
                self.assertEqual({name: (1, 1) for name in places}, self.counts(after))
                tiles = "".join(f.read_text("utf-8") for f in (after / "all").rglob("*.json"))
                # Only the failed source still has its old price.
                self.assertEqual(1, tiles.count("490000"))
                self.assertEqual(2, tiles.count("590000"))

    def test_export_gives_way_to_ocpdb(self):
        published = self.second_build()
        # The index now lists only one of the ten chargers of the export.
        output, summary, _ = self.build("next", self.german_sources(), now=NOW + DAY, previous_dir=published)
        self.assertEqual([], summary.report.errors)
        self.assertEqual([], summary.source_warnings)
        self.assertEqual(self.counts(published), self.counts(output))

        (published / "history" / "charging_export_de" / f"{self.CPO}.json.gz").unlink()
        output, summary, _ = self.build("lost", self.german_sources(), now=NOW + DAY, previous_dir=published)
        self.assertEqual([], summary.report.errors)
        self.assertEqual(
            ["charging_export_de/mob-enbwag is published, but its history is missing"], summary.source_warnings
        )
        self.assertEqual(self.counts(published), self.counts(output))

    def test_export_takes_over_when_ocpdb_has_expired(self):
        published = self.second_build()
        adapters = self.german_sources(ocpdb=None)
        output, summary, _ = self.build("failing", adapters, now=NOW + DAY, previous_dir=published)
        self.assertEqual([], summary.report.errors)
        self.assertEqual(self.counts(published), self.counts(output))

        output, summary, _ = self.build("expired", adapters, now=NOW + 15 * DAY, previous_dir=output)
        self.assertEqual([], summary.report.errors)
        self.assertEqual([], summary.missing_sources)
        self.assertEqual({"charging_export_de/mob-enbwag": (10, 10), "bnetza": (2, 0)}, self.counts(output))

    def test_expired_chargers_that_no_other_source_has_stay(self):
        published = self.second_build()
        adapters = self.german_sources(ocpdb=None, export=range(5))
        output, _, _ = self.build(
            "expired", adapters, now=NOW + 15 * DAY, previous_dir=published, accept_drop=("charging_export_de",)
        )
        self.assertEqual(
            {f"ocpdb/{self.PART}": (4, 0), "charging_export_de/mob-enbwag": (5, 5), "bnetza": (3, 0)},
            self.counts(output),
        )


class ExportPartsTest(_BuildTest):
    """Two providers of the export: one stands in for OCPDB, the other only tells which tariff in OCPDB applies."""

    LADENETZ = "ocpdb/datex2_e_clearing_net"
    BACKUP, LOOKUP = "charging_export_de/mob-enbwag", "charging_export_de/mob-echs"

    def setUp(self):
        super().setUp()
        self.descriptions = dict(SOURCE_DESCRIPTIONS)
        self.real = {a.name: a for a in run.MAIN_ADAPTERS}

    def chargers(self, key: str, count: int, *prices: str, first: int = 0) -> list[ChargingPoint]:
        source, _, part = key.partition("/")
        use = TariffUse.AD_HOC if source == "ocpdb" else TariffUse.UNSTATED
        return [
            point(
                *(tariff(price, use=use) for price in prices),
                source=source,
                sub_source=part,
                evse_id=f"DE*{'EBW' if key == self.BACKUP else 'ABC'}*E{n}",
                operator=f"DE {n}",
                latitude=49.1 + n * 0.01,
                longitude=10.0 if key == self.BACKUP else 9.0,
            )
            for n in range(first, first + count)
        ]

    def sources(self, *, listed: int | None = 30, backup: int = 20, lookup: int | None = 30, price: str = "0.49"):
        """The number of points of each provider. None for `listed` or `lookup` if the whole source fails."""
        # The last five have one tariff, so their price does not depend on the export.
        ladenetz = (
            None
            if listed is None
            else self.chargers(self.LADENETZ, listed - 5, "0.49", "0.69")
            + self.chargers(self.LADENETZ, 5, "0.49", first=listed - 5)
        )

        def fetch_ocpdb(_dir: Path, _problems: Counter[str], now: datetime):
            if ladenetz is None:
                raise RuntimeError("boom")
            return {"datex2_e_clearing_net": ladenetz}, now

        def fetch_export(_dir: Path, _problems: Counter[str], now: datetime):
            if lookup is None:
                raise RuntimeError("boom")
            return {
                "mob-enbwag": self.chargers(self.BACKUP, backup, "0.59"),
                "mob-echs": self.chargers(self.LOOKUP, lookup, price),
            }, now

        return {
            "ocpdb": replace(self.real["ocpdb"], parts=("datex2_e_clearing_net",), fetch=fetch_ocpdb),
            "charging_export_de": replace(self.real["charging_export_de"], fetch=fetch_export),
        }

    def counts(self, output: Path) -> dict[str, tuple[int, int]]:
        return {key: (s["points"], s["pricedPoints"]) for key, s in self.index(output)["sources"].items()}

    def saved(self, output: Path, key: str) -> history.Result:
        found = history.load(output / "history" / f"{key}.json.gz")
        assert found is not None
        return found.good

    def test_the_tariff_is_chosen_and_nothing_of_the_lookup_is_published(self):
        # Two more points in the export than in OCPDB.
        output, summary, _ = self.build("first", self.sources(lookup=32))
        self.assertEqual([], summary.report.errors)
        self.assertEqual({self.LADENETZ: (30, 30), self.BACKUP: (20, 20)}, self.counts(output))
        self.assertEqual([], summary.source_warnings)
        tiles = b"".join(content for path, content in self.files(output).items() if path.startswith(("all/", "fast/")))
        self.assertNotIn(b"mob-echs", tiles)
        self.assertNotIn(b"690000", tiles)

    def test_histories_keep_all_tariffs(self):
        output, _, _ = self.build("first", self.sources())
        ladenetz = self.saved(output, self.LADENETZ)
        self.assertEqual({2: 25, 1: 5}, Counter(len(p.tariffs) for p in ladenetz.points))
        self.assertEqual(5, ladenetz.counts.priced_points)
        self.assertEqual(30, len(self.saved(output, self.LOOKUP).points))
        # So another price in the export changes the choice, although OCPDB is not read.
        output, _, _ = self.build("later", self.sources(price="0.69"), keep=("ocpdb",), previous_dir=output)
        self.assertEqual((30, 30), self.counts(output)[self.LADENETZ])
        tiles = b"".join(content for path, content in self.files(output).items() if path.startswith("all/"))
        self.assertIn(b"690000", tiles)

    def test_the_choice_works_in_both_builds_of_a_day(self):
        published, _, _ = self.build("published", self.sources(), now=NOW - DAY)
        first, before, _ = self.build("one", self.sources(), keep=("ocpdb",), previous_dir=published)
        second, after, _ = self.build("two", self.sources(), keep=("charging_export_de",), previous_dir=first)
        for output, summary in ((first, before), (second, after)):
            self.assertEqual((30, 30), self.counts(output)[self.LADENETZ])
            self.assertEqual(([], []), (summary.source_warnings, summary.missing_sources))

    def test_a_missing_provider_keeps_its_result_while_the_other_is_updated(self):
        published, _, _ = self.build("published", self.sources(), now=NOW - DAY)
        output, summary, _ = self.build("no-lookup", self.sources(lookup=0, backup=21), previous_dir=published)
        self.assertEqual({self.LADENETZ: (30, 30), self.BACKUP: (21, 21)}, self.counts(output))
        self.assertEqual(NOW - DAY, self.saved(output, self.LOOKUP).run_time)
        self.assertEqual(NOW, self.saved(output, self.BACKUP).run_time)
        self.assertEqual(
            [f"{self.LOOKUP}: new result is empty, using the result of 2026-06-30"], summary.source_warnings
        )

        output, _, _ = self.build("no-backup", self.sources(backup=0), previous_dir=published)
        self.assertEqual({self.LADENETZ: (30, 30), self.BACKUP: (20, 20)}, self.counts(output))
        self.assertEqual(NOW, self.saved(output, self.LOOKUP).run_time)

    def test_an_expired_lookup_leaves_only_the_prices_unknown_that_depend_on_it(self):
        published, _, _ = self.build("published", self.sources(), now=NOW - 13 * DAY)
        output, _, _ = self.build("thirteen", self.sources(lookup=None), previous_dir=published)
        self.assertEqual((30, 30), self.counts(output)[self.LADENETZ])
        output, summary, _ = self.build("expired", self.sources(lookup=None), now=NOW + 2 * DAY, previous_dir=output)
        self.assertEqual([], summary.report.errors)
        self.assertEqual((30, 5), self.counts(output)[self.LADENETZ])
        self.assertEqual(NOW + 2 * DAY, self.saved(output, self.LADENETZ).run_time)
        self.assertTrue(any("no longer used for choosing prices" in w for w in summary.source_warnings))

    def test_without_any_lookup_the_rest_is_published(self):
        output, summary, _ = self.build("first", self.sources(lookup=0))
        self.assertEqual({self.LADENETZ: (30, 5), self.BACKUP: (20, 20)}, self.counts(output))
        self.assertEqual([self.LOOKUP], summary.missing_sources)
        self.assertEqual(
            [f"{self.LOOKUP}: not available for choosing prices, new result is empty"], summary.source_warnings
        )

    def test_a_lost_history_is_no_drop_of_the_prices_that_were_chosen(self):
        published, _, _ = self.build("published", self.sources(), now=NOW - DAY)
        (published / "history" / f"{self.LADENETZ}.json.gz").unlink()
        output, summary, _ = self.build("lost", self.sources(), previous_dir=published)
        self.assertEqual((30, 30), self.counts(output)[self.LADENETZ])
        self.assertEqual([f"{self.LADENETZ} is published, but its history is missing"], summary.source_warnings)
        with self.assertRaises(PreviousStateError):
            self.build("lower", self.sources(listed=12), previous_dir=published)

    def test_the_one_history_of_earlier_versions_is_split(self):
        old = [
            *self.chargers(self.BACKUP, 20, "0.59"),
            *(
                replace(p, sub_source="mob-chargecloudgmbh", evse_id=f"DE*CCL*E{n}", longitude=11.0)
                for n, p in enumerate(self.chargers(self.BACKUP, 40, "0.55"))
            ),
        ]
        published, _, _ = self.build("published", self.sources(), now=NOW - 2 * DAY)
        shutil.rmtree(published / "history" / "charging_export_de")
        result = history.Result(tuple(old), NOW - DAY, NOW - DAY, history.Counts(60, 60))
        history.save(published / "history" / "charging_export_de.json.gz", history.History(result))
        output, summary, _ = self.build("failing", self.sources(lookup=None), previous_dir=published)
        self.assertEqual([], summary.report.errors)
        # chargecloud is no longer allowed. The lookup is not in the old file.
        self.assertEqual({self.LADENETZ: (30, 5), self.BACKUP: (20, 20)}, self.counts(output))
        backup = self.saved(output, self.BACKUP)
        self.assertEqual((20, NOW - DAY), (len(backup.points), backup.run_time))
        self.assertFalse((output / "history" / "charging_export_de.json.gz").exists())
        self.assertEqual([self.LOOKUP], summary.missing_sources)

    def test_the_points_of_the_export_are_split_by_provider(self):
        points = self.chargers(self.LOOKUP, 2, "0.49")
        with (
            patch.object(run.germany_export, "download_files", return_value=(Path("index.json"), [])),
            patch.object(run.germany_export, "read_points", return_value=iter(points)),
            patch.object(run.germany_export, "data_time", return_value=NOW),
        ):
            parts, _ = self.real["charging_export_de"].fetch(self.root, Counter(), NOW)
        self.assertEqual({"mob-enbwag": [], "mob-echs": points}, parts)


class PatientTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.descriptions = {
            **SOURCE_DESCRIPTIONS,
            "direct": SourceDescription("Direct", "Direct Credit", Licence("CC0-1.0")),
            "export": SourceDescription("Export", "Export Credit", Licence("ODbL-1.0")),
        }
        self.calls: list[object] = []

    def patient_adapter(self, during) -> SourceAdapter:
        """Named "export". `during` gets the event while it is read patiently."""
        plain = _adapter("export", _points("export"))

        def fetch(directory: Path, problems: Counter[str], now: datetime):
            self.calls.append("plain")
            return plain.fetch(directory, problems, now)

        def patiently(directory: Path, problems: Counter[str], now: datetime, others_done: threading.Event):
            self.calls.append(during(others_done))
            return plain.fetch(directory, problems, now)

        return SourceAdapter("export", fetch, fetch_patiently=patiently)

    def run_with(self, *adapters: SourceAdapter, **kwargs):
        with self.assertLogs("ev_price_data", "INFO"):
            return run_pipeline(
                self.root / "output",
                self.root / "work",
                now=NOW,
                units_per_euro=UNITS_PER_EURO,
                descriptions=self.descriptions,
                main_adapters=adapters,
                sfoe_adapter=None,
                **kwargs,
            )

    def test_event_is_set_once_the_other_sources_are_read(self):
        release = threading.Event()
        waiting = threading.Event()
        direct = _adapter("direct", _points("direct"))

        def slow(directory: Path, problems: Counter[str], now: datetime):
            self.assertTrue(release.wait(10))
            return direct.fetch(directory, problems, now)

        def during(others_done: threading.Event) -> tuple[bool, bool]:
            before = others_done.is_set()
            release.set()
            return before, others_done.wait(10)

        self.run_with(replace(direct, fetch=slow), self.patient_adapter(during), patient=("export",))
        self.assertEqual([(False, True)], self.calls)

    def test_a_failing_other_source_counts_as_read(self):
        started = threading.Event()
        failing = _failing_adapter("direct")

        def late(directory: Path, problems: Counter[str], now: datetime):
            self.assertTrue(started.wait(10))
            return failing.fetch(directory, problems, now)

        def during(others_done: threading.Event) -> bool:
            started.set()
            return others_done.wait(10)

        summary = self.run_with(replace(failing, fetch=late), self.patient_adapter(during), patient=("export",))
        self.assertEqual([True], self.calls)
        self.assertEqual("source failed", summary.source_reasons["direct"])

    def test_without_other_sources_it_is_read_the_quick_way(self):
        self.run_with(self.patient_adapter(threading.Event.is_set), patient=("export",))
        self.assertEqual(["plain"], self.calls)

    def test_only_a_named_source_is_patient(self):
        self.run_with(self.patient_adapter(threading.Event.is_set))
        self.assertEqual(["plain"], self.calls)

    def test_a_kept_source_is_not_read_patiently(self):
        self.run_with(
            _adapter("direct", _points("direct")),
            self.patient_adapter(threading.Event.is_set),
            keep=("export",),
            patient=("export",),
        )
        self.assertEqual([], self.calls)

    def test_openstreetmap_sources_pass_the_event_to_their_download(self):
        for name, module in (("osm", run.italy), ("osm_cz", run.czechia)):
            [adapter] = [a for a in run.MAIN_ADAPTERS if a.name == name]
            event = threading.Event()
            with (
                self.subTest(name),
                patch.object(module, "download_files") as download_files,
                patch.object(module, "read_points", return_value=[]),
                patch.object(module, "data_time", return_value=NOW),
            ):
                assert adapter.fetch_patiently is not None
                adapter.fetch_patiently(self.root, Counter(), NOW, event)
                adapter.fetch(self.root, Counter(), NOW)
                self.assertEqual(
                    [(self.root, event), (self.root, None)], [c.args for c in download_files.call_args_list]
                )


class OpenStreetMapTest(unittest.TestCase):
    """Italy and Czechia ask the same server, so they are read one after the other."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.descriptions: dict[str, SourceDescription] = {}
        self.events: list[str] = []
        self.pauses: list[float] = []
        self.ways: dict[str, str] = {}
        self.czech_started = threading.Event()

    def adapter(self, name: str, *, fails: Exception | None = None, patiently=None) -> SourceAdapter:
        """The real adapter of the source, with a way of reading that records when it starts and ends."""
        [adapter] = [a for a in run.MAIN_ADAPTERS if a.name == name]
        country, latitude = ("IT", 45.0) if name == "osm" else ("CZ", 50.0)

        def fetch(directory: Path, problems: Counter[str], now: datetime, others_done=None):
            self.events.append(f"{name} started")
            self.ways[name] = "quick" if others_done is None else "patient"
            if name == "osm_cz":
                self.czech_started.set()
            elif "osm_cz" in self.names:
                # Time enough for Czechia to start, if it did not wait.
                self.czech_started.wait(0.2)
            if others_done is not None and patiently is not None:
                patiently(others_done)
            self.events.append(f"{name} ended")
            if fails is not None:
                raise fails
            return [point(source=name, country=country, latitude=latitude)], now

        return replace(adapter, fetch=fetch, fetch_patiently=fetch)

    def run_with(self, name: str, *adapters: SourceAdapter, **kwargs):
        self.names = {a.name for a in adapters}
        self.events.clear()
        self.pauses.clear()
        self.ways.clear()
        self.czech_started.clear()
        with self.assertLogs("ev_price_data", "INFO") as logs:
            summary = run_pipeline(
                self.root / name,
                self.root / f"{name}-work",
                now=NOW,
                units_per_euro=UNITS_PER_EURO,
                # A dataset without any price would not pass its checks.
                main_adapters=(*adapters, _adapter("direct", _points("direct"))),
                descriptions={
                    **SOURCE_DESCRIPTIONS,
                    "direct": SourceDescription("D", "D", Licence("CC0-1.0")),
                    **self.descriptions,
                },
                sfoe_adapter=None,
                sleep=self.sleep,
                **kwargs,
            )
        return summary, logs.output

    def sleep(self, seconds: float) -> None:
        self.pauses.append(seconds)
        self.events.append("pause")

    def test_czechia_is_read_after_italy(self):
        for fails in (None, RuntimeError("boom")):
            with self.subTest(italy_fails=fails):
                _, logs = self.run_with(
                    f"order-{fails}", self.adapter("osm", fails=fails), self.adapter("osm_cz")
                )
                self.assertEqual(["osm started", "osm ended", "osm_cz started", "osm_cz ended"], self.events)
                self.assertTrue(any("waiting until osm has been read" in line for line in logs))

    def test_czechia_is_read_at_once_without_italy(self):
        for name, adapters, keep in (
            ("kept", (self.adapter("osm"), self.adapter("osm_cz")), ("osm",)),
            ("not-selected", (self.adapter("osm_cz"),), ()),
        ):
            with self.subTest(name):
                _, logs = self.run_with(name, *adapters, keep=keep)
                self.assertEqual(["osm_cz started", "osm_cz ended"], self.events)
                self.assertFalse(any("waiting until" in line for line in logs))

    def test_a_pause_after_a_failed_download_of_italy(self):
        for number, (requested, pause) in enumerate(((None, 10), (3, 10), (45, 45), (LONGEST_PAUSE_SECONDS, 300))):
            with self.subTest(requested=requested):
                error = DownloadError("refused", 429, requested_pause=requested)
                self.run_with(f"pause-{number}", self.adapter("osm", fails=error), self.adapter("osm_cz"))
                self.assertEqual([pause], self.pauses)
                self.assertEqual(
                    ["osm started", "osm ended", "pause", "osm_cz started", "osm_cz ended"], self.events
                )

    def test_czechia_is_not_asked_after_a_too_long_requested_pause(self):
        error = DownloadError("blocked", 429, requested_pause=LONGEST_PAUSE_SECONDS + 1)
        summary, logs = self.run_with("blocked", self.adapter("osm", fails=error), self.adapter("osm_cz"))
        self.assertEqual(["osm started", "osm ended"], self.events)
        self.assertEqual([], self.pauses)
        self.assertEqual("source failed", summary.source_reasons["osm_cz"])
        self.assertTrue(any("not asked, it asked for a pause of 301 s" in line for line in logs))

    def test_no_pause_after_another_result_of_italy(self):
        for number, fails in enumerate((None, ValueError("unreadable"))):
            with self.subTest(fails=fails):
                self.run_with(f"no-pause-{number}", self.adapter("osm", fails=fails), self.adapter("osm_cz"))
                self.assertEqual([], self.pauses)

    def test_patience_for_italy_does_not_wait_for_czechia(self):
        asked = threading.Event()
        done: list[bool] = []

        def italy(others_done: threading.Event) -> None:
            asked.set()
            done.append(others_done.wait(10))

        other = _adapter("other", _points("other"))

        def late(directory: Path, problems: Counter[str], now: datetime):
            self.assertTrue(asked.wait(10))
            return other.fetch(directory, problems, now)

        self.descriptions = {"other": SourceDescription("O", "O", Licence("CC0-1.0"))}
        self.run_with(
            "patient",
            replace(other, fetch=late),
            self.adapter("osm", patiently=italy),
            self.adapter("osm_cz"),
            patient=("osm", "osm_cz"),
        )
        self.assertEqual([True], done)

    def test_czechia_is_read_the_quick_way_once_all_others_are_read(self):
        # Italy ends last, so nothing else is left to be read when Czechia starts.
        for number in range(20):
            italy, czechia = self.adapter("osm"), self.adapter("osm_cz")
            self.run_with(f"late-{number}", italy, czechia, patient=("osm_cz",), keep=("direct",))
            self.assertEqual("quick", self.ways["osm_cz"])

    def test_czechia_is_patient_while_others_are_read(self):
        asked = threading.Event()
        done: list[bool] = []

        def czechia(others_done: threading.Event) -> None:
            done.append(others_done.is_set())
            asked.set()
            done.append(others_done.wait(10))

        other = _adapter("other", _points("other"))

        def late(directory: Path, problems: Counter[str], now: datetime):
            self.assertTrue(asked.wait(10))
            return other.fetch(directory, problems, now)

        self.descriptions = {"other": SourceDescription("O", "O", Licence("CC0-1.0"))}
        self.run_with(
            "waiting",
            replace(other, fetch=late),
            self.adapter("osm"),
            self.adapter("osm_cz", patiently=czechia),
            patient=("osm_cz",),
        )
        self.assertEqual([False, True], done)

    def test_the_failure_of_one_keeps_only_its_last_result(self):
        self.run_with("published", self.adapter("osm"), self.adapter("osm_cz"))
        for failing, other in (("osm_cz", "osm"), ("osm", "osm_cz")):
            with self.subTest(failing=failing):
                summary, _ = self.run_with(
                    f"{failing}-fails",
                    self.adapter("osm", fails=RuntimeError("boom") if failing == "osm" else None),
                    self.adapter("osm_cz", fails=RuntimeError("boom") if failing == "osm_cz" else None),
                    previous_dir=self.root / "published",
                )
                self.assertEqual({failing: "source failed", other: "new result", "direct": "new result"}, summary.source_reasons)
                self.assertEqual([], summary.report.errors)
                index = json.loads((self.root / f"{failing}-fails" / "index.json").read_bytes())
                self.assertEqual({"direct", "osm", "osm_cz"}, set(index["sources"]))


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
        for option in ("--accept-drop", "--sources", "--keep", "--patient"):
            with self.subTest(option), self.assertRaises(SystemExit):
                self.main(option, "germany", side_effect=AssertionError("must not run"))

    def test_only_sources_with_a_patient_way_of_reading_can_be_patient(self):
        for name in ("ocpdb", "ndw", "sfoe"):
            with self.subTest(name), self.assertRaises(SystemExit):
                self.main("--patient", name, side_effect=AssertionError("must not run"))
        passed = []

        def pipeline(*_args, **kwargs):
            passed.append(kwargs["patient"])
            return run.RunSummary(Report(), None, 0, 0, {}, [])

        self.main("--patient", "osm", side_effect=pipeline)
        self.main(side_effect=pipeline)
        self.assertEqual([{"osm"}, set()], passed)

    def test_kept_sources_are_passed_to_the_run(self):
        passed = []

        def pipeline(*_args, **kwargs):
            passed.append((kwargs["keep"], [a.name for a in kwargs["main_adapters"]]))
            return run.RunSummary(Report(), None, 0, 0, {}, [])

        self.main("--keep", "ocpdb, sfoe", side_effect=pipeline)
        # A name that is not selected is ignored.
        self.assertEqual(0, self.main("--sources", "ndw", "--keep", "ocpdb", side_effect=pipeline)[0])
        self.assertEqual({"ocpdb", "sfoe"}, passed[0][0])
        self.assertEqual(["ndw"], passed[1][1])

    def test_only_the_main_dataset_decides_the_exit_code(self):
        summary = run.RunSummary(Report(), Report(errors=["broken\nfile"]), 0, 0, {}, ["ocpdb: source failed"])
        code, out = self.main(return_value=summary)
        self.assertEqual(0, code)
        self.assertEqual("::warning::ocpdb: source failed\n::warning::sfoe: broken file\n", out)
        code, out = self.main(return_value=run.RunSummary(Report(errors=["bad"]), None, 0, 0, {}, []))
        self.assertEqual((1, "::error::main: bad\n"), (code, out))

    def test_missing_sources_are_an_output_of_the_step_if_the_rest_is_published(self):
        for errors, reasons, expected in (
            ([], {"ndw": "new result", "ocpdb": "kept", "sfoe": "kept"}, "kept_sources=ocpdb sfoe\nfailed_sources=\n"),
            (
                [],
                {"ndw": "source failed", "ocpdb/a": "kept", "ocpdb/b": "kept", "sfoe": "kept"},
                "kept_sources=ocpdb sfoe\nfailed_sources=ndw\n",
            ),
            (
                [],
                {"ocpdb/a": "source failed", "ocpdb/b": "new result", "osm": "source failed"},
                "kept_sources=\nfailed_sources=ocpdb/a osm\n",
            ),
            ([], {"ocpdb": "first result"}, "kept_sources=\nfailed_sources=\n"),
            (
                [],
                {"ndw": "source failed", "osm": "source failed", "sfoe": "new result is empty"},
                "kept_sources=\nfailed_sources=ndw osm\n",
            ),
            (["bad"], {"ocpdb": "kept"}, ""),
        ):
            summary = run.RunSummary(Report(errors=errors), None, 0, 0, reasons, [], ["ocpdb", "osm"])
            expected = expected and f"missing_sources=ocpdb osm\n{expected}"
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
