import importlib.util
import json
import logging
import os
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

_PATH = Path(__file__).resolve().parent.parent / "trigger" / "trigger_workflows.py"
_SPEC = importlib.util.spec_from_file_location("trigger_workflows", _PATH)
tw = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(tw)

TOKEN = "github_pat_secret123"


def at(day, hour, minute=0, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC)


def runs(*statuses):
    return 200, {}, json.dumps({"workflow_runs": [{"status": status} for status in statuses]}).encode()


def index(created):
    return 200, {}, json.dumps({"created": created.strftime("%Y-%m-%dT%H:%M:%SZ")}).encode()


def finished(*results):
    """Completed runs, each given as (conclusion, time of creation)."""
    listed = [{"status": "completed", "conclusion": conclusion, "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ")}
              for conclusion, created in results]
    return 200, {}, json.dumps({"workflow_runs": listed}).encode()


IDLE = runs("completed")
STARTED = 200, {}, b'{"workflow_run_id": 1}'
MISSING = 404, {}, b""


class Clock:
    def __init__(self, now):
        self.now = now
        self.pauses = []

    def sleep(self, seconds):
        self.pauses.append(seconds)
        self.now += timedelta(seconds=seconds)


class GitHub:
    """Answers in the given order. An exception in the list is raised."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.requests = []

    def __call__(self, method, url, headers, body):
        self.requests.append((method, url, headers, body))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    @property
    def methods(self):
        return [("INDEX" if url.endswith("index.json") else method) for method, url, _, _ in self.requests]


def make(*answers, now=at(26, 3, 17), dry_run=False):
    github, clock = GitHub(*answers), Clock(now)
    trigger = tw.Trigger(tw.DEFAULT_REPOSITORY, TOKEN, dry_run=dry_run, send=github,
                         now=lambda: clock.now, sleep=clock.sleep)
    return trigger, github, clock


class Quiet(unittest.TestCase):
    def setUp(self):
        logs = self.assertLogs("trigger", logging.DEBUG)
        self.logs = logs.__enter__()
        self.addCleanup(logs.__exit__, None, None, None)
        tw.log.debug("test starts")


class SlotTest(unittest.TestCase):
    def test_next_slot(self):
        self.assertEqual(tw.next_slot("status-fr", at(26, 3, 7)), at(26, 3, 17))
        self.assertEqual(tw.next_slot("status-fr", at(26, 3, 6, 59)), at(26, 3, 7))
        self.assertEqual(tw.next_slot("daily", at(26, 3, 17)), at(26, 9, 17))
        self.assertEqual(tw.next_slot("daily", at(26, 9, 18)), at(26, 15, 17))
        self.assertEqual(tw.next_slot("amenities", at(26, 1, 46)), at(26, 1, 47))
        self.assertEqual(tw.next_slot("amenities", at(26, 1, 47)), at(27, 1, 47))

    def test_status_fr_every_10_minutes(self):
        slot, found = at(26, 0), []
        while (slot := tw.next_slot("status-fr", slot)) < at(27, 0):
            found.append(slot)
        self.assertEqual(found, [at(26, 0, 7) + timedelta(minutes=10 * step) for step in range(144)])

    def test_day_change(self):
        self.assertEqual(tw.next_slot("status-fr", at(26, 23, 57)), at(27, 0, 7))
        self.assertEqual(tw.next_slot("daily", at(31, 16)), datetime(2027, 1, 1, 3, 17, tzinfo=UTC))


class DailyDaysTest(Quiet):
    def starts(self, created, slot):
        trigger, github, _ = make(IDLE, index(created), STARTED, now=slot)
        self.assertEqual(trigger.check("daily"), tw.OK)
        return "POST" in github.methods

    def test_one_run_on_a_normal_day(self):
        created = at(26, 3, 17, 5)
        self.assertFalse(self.starts(created, at(26, 9, 17)))
        self.assertFalse(self.starts(created, at(26, 15, 17)))
        self.assertTrue(self.starts(created, at(27, 3, 17)))

    def test_back_to_the_first_slot_after_a_retry(self):
        for hour in (9, 15):
            created = at(26, hour, 17, 5)
            self.assertTrue(self.starts(created, at(27, 3, 17)), hour)

    def test_late_run_of_the_evening_counts_for_the_next_day(self):
        self.assertFalse(self.starts(at(26, 22), at(27, 3, 17)))

    def test_check_before_the_first_slot_belongs_to_the_day_before(self):
        self.assertFalse(self.starts(at(26, 3, 17), at(27, 2)))


class AmenitiesTest(Quiet):
    NOW = at(28, 1, 47)

    def methods(self, answer, dry_run=False):
        trigger, github, _ = make(answer, STARTED, now=self.NOW, dry_run=dry_run)
        self.assertEqual(trigger.check("amenities"), tw.OK)
        return github.methods

    def test_not_started_after_a_recent_success(self):
        for age in (timedelta(), timedelta(days=6), timedelta(days=6.5)):
            self.assertEqual(self.methods(finished(("success", self.NOW - age))), ["GET"], age)

    def test_started_after_an_old_success(self):
        for age in (timedelta(days=6.5, seconds=1), timedelta(days=7), timedelta(days=30)):
            self.assertEqual(self.methods(finished(("success", self.NOW - age))), ["GET", "POST"], age)

    def test_started_without_a_success(self):
        yesterday = self.NOW - timedelta(days=1)
        for answer in (finished(), finished(("failure", yesterday), ("cancelled", yesterday))):
            self.assertEqual(self.methods(answer), ["GET", "POST"])

    def test_failed_week_is_tried_again(self):
        answer = finished(("failure", self.NOW - timedelta(days=1)), ("success", self.NOW - timedelta(days=8)))
        self.assertEqual(self.methods(answer), ["GET", "POST"])

    def test_newest_success_counts(self):
        answer = finished(("success", self.NOW - timedelta(days=14)), ("success", self.NOW - timedelta(days=2)))
        self.assertEqual(self.methods(answer), ["GET"])

    def test_dispatch_url(self):
        trigger, github, _ = make(finished(), STARTED, now=self.NOW)
        self.assertEqual(trigger.check("amenities"), tw.OK)
        self.assertTrue(github.requests[1][1].endswith("/actions/workflows/amenities.yml/dispatches"))

    def test_dry_run_only_reads(self):
        self.assertEqual(self.methods(finished(), dry_run=True), ["GET"])

    def test_unreadable_time_never_starts(self):
        for created in ("yesterday", "2026-12-27T01:47:00", None, 5):
            listed = [{"status": "completed", "conclusion": "success", "created_at": created}]
            answer = 200, {}, json.dumps({"workflow_runs": listed}).encode()
            trigger, github, _ = make(*[answer] * 4, now=self.NOW)
            self.assertEqual(trigger.check("amenities"), tw.FAILED, created)
            self.assertEqual(github.methods, ["GET"] * 4)


class CheckTest(Quiet):
    def test_dispatch_request(self):
        trigger, github, _ = make(IDLE, (204, {}, b""))
        self.assertEqual(trigger.check("status-fr"), tw.OK)
        method, url, headers, body = github.requests[1]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://api.github.com/repos/NikolayShaparin/ev-price-data/actions/workflows/"
                              "status-fr.yml/dispatches")
        self.assertEqual(json.loads(body), {"ref": "main"})
        self.assertEqual(headers["User-Agent"], "workflow-trigger")

    def test_skips_active_runs(self):
        for name in tw.SLOTS:
            for status in ("queued", "in_progress", "waiting", "pending", "requested"):
                trigger, github, _ = make(runs("completed", status))
                self.assertEqual(trigger.check(name), tw.OK)
                self.assertEqual(github.methods, ["GET"])

    def test_nothing_published(self):
        trigger, github, _ = make(IDLE, MISSING, STARTED)
        self.assertEqual(trigger.check("daily"), tw.OK)
        self.assertEqual(github.methods, ["GET", "INDEX", "POST"])
        self.assertNotIn("Authorization", github.requests[1][2])
        self.assertEqual(github.requests[1][1], "https://nikolayshaparin.github.io/ev-price-data/index.json")

    def test_unreadable_index_starts(self):
        for answer in (TimeoutError(), (500, {}, b""), (200, {}, b"<html>"), (200, {}, b"[]")):
            trigger, github, _ = make(IDLE, answer, STARTED)
            self.assertEqual(trigger.check("daily"), tw.OK)
            self.assertEqual(github.methods, ["GET", "INDEX", "POST"])

    def test_failing_check_never_starts(self):
        trigger, github, clock = make(TimeoutError(), (502, {}, b""), (200, {}, b"<html>"), OSError("down"))
        self.assertEqual(trigger.check("daily"), tw.FAILED)
        self.assertEqual(github.methods, ["GET"] * 4)
        self.assertEqual(clock.pauses, list(tw.PAUSES))

    def test_retries_end_before_the_next_slot_of_status_fr(self):
        start = at(26, 3, 7)
        trigger, _, clock = make(*[TimeoutError()] * 4, now=start)
        self.assertEqual(trigger.check("status-fr"), tw.FAILED)
        self.assertLess(clock.now, tw.next_slot("status-fr", start))

    def test_lost_answer_does_not_start_twice(self):
        for lost in (TimeoutError(), (502, {}, b"")):
            trigger, github, _ = make(IDLE, MISSING, lost, runs("queued"))
            self.assertEqual(trigger.check("daily"), tw.OK)
            self.assertEqual(github.methods, ["GET", "INDEX", "POST", "GET"])

    def test_repeats_dispatch_if_no_run_appeared(self):
        trigger, github, _ = make(IDLE, TimeoutError(), IDLE, STARTED)
        self.assertEqual(trigger.check("status-fr"), tw.OK)
        self.assertEqual(github.methods, ["GET", "POST", "GET", "POST"])

    def test_rate_limit(self):
        now = at(26, 3, 17)
        reset = str(int(now.timestamp()) + 500)
        for headers, wait in (({"retry-after": "200"}, 200),
                              ({"x-ratelimit-remaining": "0", "x-ratelimit-reset": reset}, 500),
                              ({}, 60)):
            trigger, _, clock = make((429, headers, b""), IDLE, STARTED, now=now)
            self.assertEqual(trigger.check("status-fr"), tw.OK)
            self.assertEqual(clock.pauses, [wait])

    def test_long_rate_limit_is_left_to_the_next_slot(self):
        trigger, github, clock = make((403, {"retry-after": "3600"}, b""))
        self.assertEqual(trigger.check("status-fr"), tw.FAILED)
        self.assertEqual((len(github.requests), clock.pauses), (1, []))

    def test_refused_token_is_not_retried(self):
        for status in (401, 403, 404):
            trigger, github, clock = make(IDLE, (status, {}, b"{}"))
            self.assertEqual(trigger.check("status-fr"), tw.REFUSED)
            self.assertEqual((len(github.requests), clock.pauses), (2, []))
            self.assertIn("token", self.logs.output[-1])

    def test_dry_run_only_reads(self):
        trigger, github, _ = make(IDLE, MISSING, dry_run=True)
        self.assertEqual(trigger.check("daily"), tw.OK)
        self.assertEqual(github.methods, ["GET", "INDEX"])

    def test_token_is_not_logged_and_not_in_urls(self):
        trigger, github, _ = make(OSError("down"), (429, {}, b""), IDLE, (401, {}, b""))
        trigger.check("status-fr")
        self.assertNotIn(TOKEN, "\n".join(self.logs.output))
        self.assertFalse(any(TOKEN in url for _, url, _, _ in github.requests))


class Stop(BaseException):
    pass


class LoopTest(Quiet):
    def loop(self, name, start, checks, jump=None):
        clock = Clock(start)
        times = []

        def check(_name):
            times.append(clock.now)
            if len(times) == checks:
                raise Stop
            if jump and len(times) == 1:
                clock.now += jump
            raise RuntimeError("a failure must not end the loop")

        trigger = tw.Trigger(tw.DEFAULT_REPOSITORY, TOKEN, send=None, now=lambda: clock.now, sleep=clock.sleep)
        trigger.check = check
        with self.assertRaises(Stop):
            trigger.run_forever(name)
        return times

    def test_runs_at_the_slots_over_the_day_change(self):
        self.assertEqual(self.loop("status-fr", at(26, 23, 40), 3), [at(26, 23, 47), at(26, 23, 57), at(27, 0, 7)])

    def test_no_catch_up_after_downtime(self):
        self.assertEqual(self.loop("status-fr", at(26, 1), 3, jump=timedelta(hours=5)),
                         [at(26, 1, 7), at(26, 6, 17), at(26, 6, 27)])


class TokenTest(unittest.TestCase):
    def test_from_file_or_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "token"
            path.write_text(TOKEN + "\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN_FILE": str(path), "GITHUB_TOKEN": "other"}):
                self.assertEqual(tw.read_token(), TOKEN)
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": TOKEN}, clear=True):
            self.assertEqual(tw.read_token(), TOKEN)

    def test_error_does_not_show_the_token(self):
        for value in ("", "abc\ndef", "abc def"):
            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": value}, clear=True):
                with self.assertRaises(ValueError) as caught:
                    tw.read_token()
                self.assertNotIn("abc", str(caught.exception))


class RedirectTest(unittest.TestCase):
    """Real requests to two servers on this machine."""

    def serve(self, status, headers):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_POST = do_GET

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/", seen

    def test_no_redirect_with_the_token(self):
        target, reached = self.serve(200, {})
        source, _ = self.serve(302, {"Location": target})
        for method in ("GET", "POST"):
            status, _, _ = tw.send(method, source, {"Authorization": "Bearer " + TOKEN}, None)
            self.assertEqual(status, 302)
        self.assertEqual(reached, [])
        self.assertEqual(tw.send("GET", source, {}, None)[0], 200)


if __name__ == "__main__":
    unittest.main()
