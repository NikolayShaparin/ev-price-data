import gzip
import json
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from ev_price_data import history
from ev_price_data.dataset import Licence
from ev_price_data.model import ChargingPoint
from ev_price_data.run import (
    SFOE_LICENCE,
    SOURCE_DESCRIPTIONS,
    SourceAdapter,
    SourceDescription,
    run_pipeline,
)

from .examples import NOW, UNITS_PER_EURO, point, tariff

DAY = timedelta(days=1)


def _adapter(name: str, points: list[ChargingPoint], *, data_time: datetime = NOW, is_register: bool = False):
    def fetch(_dir: Path, _problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
        return list(points), data_time

    return SourceAdapter(name, fetch, is_register=is_register)


def _failing_adapter(name: str):
    def fetch(_dir: Path, _problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
        raise RuntimeError("boom")

    return SourceAdapter(name, fetch)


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
        logs: list[str] = []
        summary = run_pipeline(
            output,
            work,
            units_per_euro=UNITS_PER_EURO,
            descriptions=self.descriptions,
            log=logs.append,
            **kwargs,
        )
        return output, summary, logs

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


if __name__ == "__main__":
    unittest.main()
