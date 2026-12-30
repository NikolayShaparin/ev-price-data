import contextlib
import io
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ev_price_data import dc_amenities, freshness

# A Wednesday. The week began on 2026-12-28.
NOW = datetime(2026, 12, 30, 1, 47, tzinfo=UTC)
SITE = {"lat": 40.0, "lon": -20.0, "places": []}


class FreshnessTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.file = Path(directory.name) / "amenities.json"
        self.other = Path(directory.name) / "amenities"
        self.superchargers()
        dc_amenities._write(self.other, dc_amenities._files([SITE], 0, datetime(2026, 12, 29, 2, tzinfo=UTC)))

    def superchargers(self, **fields: Any) -> None:
        content = {"schema": 1, "created": "2026-12-28T01:50:00Z", "sites": [SITE]} | fields
        self.file.write_text(json.dumps(content), encoding="utf-8")

    def index(self, **fields: Any) -> None:
        path = self.other / "index.json"
        path.write_text(json.dumps(json.loads(path.read_bytes()) | fields), encoding="utf-8")

    def output(self, *arguments: str, now: datetime = NOW) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(freshness.main(arguments, clock=lambda: now), 0)
        return out.getvalue()

    def fresh(self, now: datetime = NOW) -> tuple[bool, bool]:
        lines = self.output("--superchargers", str(self.file), "--other", str(self.other), now=now).splitlines()
        self.assertEqual([line.split("=")[0] for line in lines], ["superchargers", "other"])
        return lines[0].endswith("=true"), lines[1].endswith("=true")

    def test_files_of_this_week(self) -> None:
        self.assertEqual(self.fresh(), (True, True))
        self.assertEqual(self.fresh(datetime(2027, 1, 3, 23, 59, tzinfo=UTC)), (True, True))

    def test_the_next_weekly_run_collects_everything_whenever_the_files_were_made(self) -> None:
        self.superchargers(created="2027-01-03T23:59:59Z")
        self.index(created="2027-01-03T23:59:59Z")
        self.assertEqual(self.fresh(datetime(2027, 1, 4, 1, 47, tzinfo=UTC)), (False, False))

    def test_the_week_begins_on_monday_in_utc(self) -> None:
        self.superchargers(created="2026-12-28T00:00:00Z")
        self.index(created="2026-12-28T00:30:00+01:00")
        self.assertEqual(self.fresh(), (True, False))

    def test_unusable_time(self) -> None:
        for created in (None, "", "yesterday", 5, "2026-12-29T02:00:00", "2026-12-31T00:00:00Z"):
            with self.subTest(created):
                self.superchargers(created=created)
                self.index(created=created)
                self.assertEqual(self.fresh(), (False, False))

    def test_missing_time(self) -> None:
        self.file.write_text(json.dumps({"schema": 1, "sites": [SITE]}), encoding="utf-8")
        self.assertEqual(self.fresh(), (False, True))

    def test_files_that_fail_their_check(self) -> None:
        next(self.other.glob("10/*/*.json")).write_bytes(b"{}")
        for fields in ({"schema": 2}, {"sites": []}, {"sites": None}):
            with self.subTest(fields):
                self.superchargers(**fields)
                self.assertEqual(self.fresh(), (False, False))
        self.file.write_bytes(b"[")
        self.assertEqual(self.fresh(), (False, False))
        self.file.unlink()
        self.assertEqual(self.fresh(), (False, False))

    def test_without_files(self) -> None:
        self.assertEqual(self.output(), "superchargers=false\nother=false\n")


if __name__ == "__main__":
    unittest.main()
