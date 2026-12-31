import gzip
import json
import tempfile
import unittest
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from ev_price_data.history import (
    SMALL_LOSS,
    Counts,
    Drop,
    History,
    HistoryError,
    Reason,
    Result,
    choose,
    load,
    save,
)
from ev_price_data.model import ComponentKind, Current, Tax, TariffUse

from .examples import NOW, component, point, tariff

DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)
FULL = Counts(100, 100)
LOW = Counts(50, 50)


def result(run_time: datetime = NOW, counts: Counts = FULL, operator: str = "A") -> Result:
    return Result((point(tariff("0.49"), operator=operator),), run_time - DAY, run_time, counts)


class ChooseTest(unittest.TestCase):
    def assert_old_used(self, choice, history, reason, expired=False):
        self.assertEqual(reason, choice.reason)
        self.assertEqual(expired, choice.expired)
        self.assertEqual(history.good.data_time, choice.data_time)
        self.assertEqual(history.good, choice.history.good)
        self.assertEqual(["A"], [p.operator for p in choice.points])
        self.assertEqual([not expired], [bool(p.tariffs) for p in choice.points])

    def test_new_result(self):
        new = result(NOW + DAY, operator="B")
        choice = choose(new, History(result()), NOW + DAY)
        self.assertEqual((Reason.NEW, new.points, new.data_time), (choice.reason, choice.points, choice.data_time))
        self.assertEqual(History(new), choice.history)

    def test_failing_source(self):
        history = History(result())
        self.assert_old_used(choose(None, history, NOW + DAY), history, Reason.FAILED)

    def test_drop_of_30_percent_is_accepted_and_more_is_not(self):
        history = History(result(counts=Counts(1000, 1000)))
        for counts, accepted in (
            (Counts(700, 700), True),
            (Counts(699, 1000), False),
            (Counts(1000, 699), False),
            (Counts(2000, 700), True),
        ):
            with self.subTest(counts=counts):
                choice = choose(result(NOW + DAY, counts, "B"), history, NOW + DAY)
                self.assertEqual(Reason.NEW if accepted else Reason.DROPPED, choice.reason)

    def test_small_loss_is_tolerated_whatever_the_size(self):
        for old, new, accepted in (
            (Counts(5, 5), Counts(3, 3), True),
            (Counts(5, 5), Counts(1, 0), True),
            (Counts(5, 5), Counts(0, 0), False),
            (Counts(20, 20), Counts(10, 10), True),
            (Counts(20, 20), Counts(9, 20), False),
            (Counts(20, 20), Counts(20, 9), False),
            (Counts(1000, 1000), Counts(700, 700), True),
            (Counts(1000, 1000), Counts(699, 1000), False),
        ):
            with self.subTest(old=old, new=new):
                before = History(result(counts=old))
                choice = choose(result(NOW + DAY, new), before, NOW + DAY, tolerated_loss=SMALL_LOSS)
                self.assertEqual(accepted, choice.reason is Reason.NEW)

    def test_old_result_is_used_for_14_days(self):
        history = History(result())
        self.assert_old_used(choose(None, history, NOW + 14 * DAY), history, Reason.FAILED)
        self.assert_old_used(choose(None, history, NOW + 14 * DAY + SECOND), history, Reason.FAILED, expired=True)

    def test_expired_history_keeps_its_prices_for_later(self):
        choice = choose(None, History(result()), NOW + 100 * DAY)
        self.assertTrue(choice.history.good.points[0].tariffs)

    def test_first_run(self):
        new = result()
        choice = choose(new, None, NOW)
        self.assertEqual((Reason.FIRST, new.points, History(new)), (choice.reason, choice.points, choice.history))
        for new, reason in (
            (None, Reason.FAILED),
            (Result((), NOW, NOW, Counts(0, 0)), Reason.EMPTY),
        ):
            with self.subTest(reason=reason):
                choice = choose(new, None, NOW)
                self.assertEqual((reason, (), None, None), (choice.reason, choice.points, choice.data_time, choice.history))

    def run_days(self, counts_by_day):
        """One run a day after a full result of day 0. None is a failed run. Returns the choices by day."""
        history = History(result())
        choices = {}
        for day, counts in counts_by_day.items():
            new = None if counts is None else result(NOW + day * DAY, counts, "B")
            choices[day] = choose(new, history, NOW + day * DAY)
            history = choices[day].history
        return choices

    def first_day(self, choices, reason):
        return next((day for day, choice in choices.items() if choice.reason is reason), None)

    def test_lasting_drop_is_accepted_after_14_days(self):
        choices = self.run_days({day: LOW for day in range(1, 17)})
        self.assertEqual(15, self.first_day(choices, Reason.LASTING_DROP))
        self.assertEqual(Drop(NOW + DAY, LOW, 14), choices[14].history.drop)
        self.assertFalse(choices[14].expired)
        self.assertEqual(50, choices[15].sites_lost)
        self.assertFalse(choices[15].expired)
        self.assertEqual(History(result(NOW + 15 * DAY, LOW, "B")), choices[15].history)
        self.assertEqual(Reason.NEW, choices[16].reason)

    def test_drop_that_starts_late_must_first_be_stable(self):
        choices = self.run_days({day: LOW for day in range(20, 30)})
        self.assertTrue(choices[20].expired)
        self.assertEqual(Reason.DROPPED, choices[26].reason)
        self.assertEqual(27, self.first_day(choices, Reason.LASTING_DROP))

    def test_stability_needs_5_runs(self):
        choices = self.run_days({day: LOW for day in (15, 25, 26, 27, 28)})
        self.assertEqual(28, self.first_day(choices, Reason.LASTING_DROP))

    def test_unstable_results_are_not_accepted(self):
        choices = self.run_days({day: Counts(50, 50) if day % 2 else Counts(40, 40) for day in range(1, 40)})
        self.assertIsNone(self.first_day(choices, Reason.LASTING_DROP))
        self.assertTrue(choices[39].expired)

    def test_deviation_of_10_percent_is_stable_and_more_is_not(self):
        for counts, runs in ((Counts(55, 45), 2), (Counts(56, 50), 1), (Counts(50, 44), 1)):
            with self.subTest(counts=counts):
                choices = self.run_days({1: LOW, 2: counts})
                self.assertEqual(runs, choices[2].history.drop.runs)

    def test_failed_runs_do_not_end_a_series_and_empty_ones_do(self):
        self.assertEqual(2, self.run_days({1: LOW, 2: None, 3: LOW})[3].history.drop.runs)
        choices = self.run_days({1: LOW, 2: Counts(0, 0), 3: LOW})
        self.assertEqual(Reason.EMPTY, choices[2].reason)
        self.assertIsNone(choices[2].history.drop)
        self.assertEqual(1, choices[3].history.drop.runs)

    def test_recovery_ends_a_series(self):
        choices = self.run_days({1: LOW, 2: FULL})
        self.assertIsNone(choices[2].history.drop)


class SaveTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "history" / "test.json.gz"

    def history(self) -> History:
        full = tariff(
            component(
                "0.490",
                vat="19",
                tax=Tax.NET,
                days=frozenset({0, 6}),
                start=time(8),
                end=time(20, 30),
                valid_from=date(2026, 1, 1),
                valid_until=date(2027, 1, 1),
                from_minute=5,
                until_minute=60,
                min_power=Decimal("11"),
                max_power=Decimal("1E+2"),
                other=frozenset({"b", "a"}),
            ),
            component(None, ComponentKind.IDLE, step_seconds=900),
            use=TariffUse.AD_HOC,
            valid_from=datetime(2026, 1, 1, tzinfo=ZoneInfo("Europe/Berlin")),
            valid_until=NOW,
            unsupported=frozenset({"max_kwh"}),
        )
        everything = point(
            full,
            tariff("0.59"),
            sub_source="part",
            point_id="1\ud800",
            evse_id="DE*ABC*E1",
            operator="Ä",
            party="DE*ABC",
            site_name="Markt",
            power_kw=150.5,
            current=Current.DC,
            updated=NOW,
        )
        points = (everything, point(), point(full, tariff("0.59"), power_kw=22.0))
        good = Result(points, NOW - DAY, NOW, Counts(2, 2))
        return History(good, Drop(NOW, Counts(1, 0), 3))

    def test_round_trip(self):
        for history in (self.history(), History(result()), History(Result((), NOW, NOW, Counts(0, 0)))):
            save(self.path, history)
            loaded = load(self.path)
            self.assertEqual(history, loaded)
            self.assertEqual(repr(history.drop), repr(loaded.drop))
        save(self.path, self.history())
        [first, _, third] = load(self.path).good.points
        self.assertIs(first.tariffs, third.tariffs)
        self.assertEqual("0.490", str(first.tariffs[0].components[0].price))
        self.assertIsInstance(first.current, Current)

    def test_same_history_gives_the_same_bytes(self):
        save(self.path, self.history())
        first = self.path.read_bytes()
        save(self.path, load(self.path))
        self.assertEqual(first, self.path.read_bytes())
        self.assertEqual(bytes(4), first[4:8])

    def test_placeholder_time_of_an_earlier_run_is_unknown(self):
        times = (datetime(1, 1, 1, tzinfo=UTC), NOW)
        points = tuple(point(updated=updated) for updated in times)
        save(self.path, History(Result(points, NOW, NOW, Counts(1, 0))))
        self.assertEqual([None, NOW], [p.updated for p in load(self.path).good.points])

    def test_no_file(self):
        self.assertIsNone(load(self.path))

    def assert_rejected(self, content: bytes, message: str):
        self.path.write_bytes(content)
        with self.assertRaisesRegex(HistoryError, message):
            load(self.path)

    def test_damaged_file(self):
        save(self.path, self.history())
        content = self.path.read_bytes()
        flipped = bytearray(content)
        flipped[len(content) // 2] ^= 0xFF
        for name, damaged in (
            ("empty", b""),
            ("not compressed", b"{}"),
            ("cut off", content[:-20]),
            ("bit flipped", bytes(flipped)),
            ("not JSON", gzip.compress(b"{")),
            ("not an object", gzip.compress(b"[]")),
            ("nothing", gzip.compress(b"{}")),
            ("nested", gzip.compress(b"[" * 100_000)),
        ):
            with self.subTest(name):
                self.assert_rejected(damaged, "damaged")

    def test_wrong_values(self):
        save(self.path, self.history())
        document = json.loads(gzip.decompress(self.path.read_bytes()))
        changes = {
            "time without zone": lambda d: d.update(runTime="2026-01-01T00:00:00"),
            "number as name": lambda d: d["points"][0].__setitem__(8, 5),
            "row too short": lambda d: d["points"][0].pop(),
            "negative position": lambda d: d["points"][0].__setitem__(-1, -1),
            "position too high": lambda d: d["points"][0].__setitem__(-1, 99),
            "unreadable decimal": lambda d: d["tariffs"][0][0][1][0].__setitem__(1, "x"),
            "unknown enum": lambda d: d["tariffs"][0][0].__setitem__(2, "x"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                changed = json.loads(json.dumps(document))
                change(changed)
                self.assert_rejected(gzip.compress(json.dumps(changed).encode()), "damaged")

    def test_unknown_version_and_other_fields(self):
        save(self.path, self.history())
        document = json.loads(gzip.decompress(self.path.read_bytes()))
        self.assert_rejected(gzip.compress(json.dumps({**document, "version": 2}).encode()), "unknown version 2")
        document["fields"]["Conditions"].append("new")
        self.assert_rejected(gzip.compress(json.dumps(document).encode()), "other fields")

    def test_fields_of_the_published_files(self):
        """Another list makes all published files unreadable, so that for one run no source has an earlier result."""
        expected = {
            "ChargingPoint": "source country time_zone latitude longitude sub_source point_id evse_id operator"
            " party site_name power_kw current updated tariffs",
            "RawTariff": "currency components tax use valid_from valid_until unsupported",
            "PriceComponent": "kind price vat_percent conditions tax step_seconds",
            "Conditions": "days start end valid_from valid_until from_minute until_minute min_power max_power other",
            "Counts": "sites priced_points",
            "Drop": "since counts runs",
        }
        save(self.path, self.history())
        written = json.loads(gzip.decompress(self.path.read_bytes()))["fields"]
        self.assertEqual(expected, {name: " ".join(names) for name, names in written.items()})


if __name__ == "__main__":
    unittest.main()
