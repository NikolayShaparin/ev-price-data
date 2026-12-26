import io
import json
import logging
import tempfile
import threading
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from ev_price_data import progress, run
from ev_price_data.checks import Report

from .examples import NOW, UNITS_PER_EURO, point, tariff

ENVIRONMENT = {
    "GITHUB_TOKEN": "secret-token",
    "GITHUB_REPOSITORY": "owner/repo",
    "GITHUB_SHA": "abc",
    "GITHUB_RUN_ID": "77",
}


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class ProgressTest(unittest.TestCase):
    def setUp(self):
        self.collected = progress.Progress(["ocpdb", "ndw"])
        self.logger = logging.getLogger("ev_price_data")
        level = self.logger.level
        self.logger.setLevel(logging.INFO)
        self.addCleanup(self.logger.setLevel, level)
        self.logger.addHandler(self.collected)
        self.addCleanup(self.logger.removeHandler, self.collected)
        self.clock = _Clock()
        self.sent: list[tuple[str, str, dict]] = []

    def check(self, send=None, **kwargs) -> progress.CheckRun:
        def record(method, url, body):
            self.sent.append((method, url, dict(body)))
            return {"id": 5}

        return progress.CheckRun(
            self.collected, send or record, url="u/check-runs", sha="abc", run_id="77", clock=self.clock, **kwargs
        )

    def log(self, name: str, message: str, **extra) -> None:
        logging.getLogger(f"ev_price_data.{name}").info(message, extra=extra)

    def test_updates_are_throttled_and_repeated_while_nothing_happens(self):
        check = self.check()
        check.tick()
        [(method, url, body)] = self.sent
        self.assertEqual(("POST", "u/check-runs", "in_progress"), (method, url, body["status"]))
        self.assertEqual((progress.CHECK_NAME, "abc", "77"), (body["name"], body["head_sha"], body["external_id"]))

        self.log("ocpdb", "page 1")
        for seconds, updates in ((29, 1), (1, 2), (119, 2), (1, 3)):
            self.clock.now += seconds
            check.tick()
            with self.subTest(after=self.clock.now):
                self.assertEqual(updates, len(self.sent))
        method, url, body = self.sent[-1]
        self.assertEqual(("PATCH", "u/check-runs/5"), (method, url))
        self.assertIn("run 77.", body["output"]["summary"])
        self.assertIn("UTC", body["output"]["summary"])
        self.assertIn("page 1", body["output"]["summary"])

    def test_the_check_run_is_completed_and_its_id_stored(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            check = self.check(output_file=str(output))
            check.start()
            check.close("success")
            self.assertEqual("check_run_id=5\n", output.read_text("utf-8"))
        method, _, body = self.sent[-1]
        self.assertEqual(("PATCH", "completed", "success"), (method, body["status"], body["conclusion"]))

    def test_an_api_error_is_logged_once_without_its_text(self):
        def send(method, url, body):
            raise ValueError("Invalid header value b'Bearer secret-token'")

        check = self.check(send)
        with self.assertLogs("ev_price_data.progress") as logs:
            check.tick()
            self.clock.now += 200
            check.tick()
            check.start()
            check.close("failure")
        [line] = logs.output
        self.assertIn("ValueError", line)
        self.assertNotIn("secret-token", line)

    def test_an_error_status_is_named(self):
        error = HTTPError("u", 403, "Forbidden", Message(), io.BytesIO())
        self.addCleanup(error.close)

        def send(method, url, body):
            raise error

        with self.assertLogs("ev_price_data.progress") as logs:
            self.check(send).tick()
        self.assertIn("status 403", logs.output[0])

    def test_check_run_only_in_a_complete_environment(self):
        self.assertIsNotNone(progress.check_run(self.collected, ENVIRONMENT))
        for name in ENVIRONMENT:
            with self.subTest(missing=name):
                self.assertIsNone(progress.check_run(self.collected, {**ENVIRONMENT, name: ""}))

    def test_table_of_sources_and_stages(self):
        self.log("ocpdb", "reading started", state="running")
        self.log("ocpdb", "waiting | long")
        self.assertIn("reading ocpdb", self.collected.title())
        self.log("ndw", "read", state="done", seconds=75.4, points=12, priced=9)
        self.log("ndw", "new result", reason="new result")
        self.log("run", "writing: started", stage="writing")
        self.log("run", "writing: ended", stage="writing", seconds=3661)
        table = self.collected.table()
        self.assertIn("| ndw | done | 0:01:15 | 12 | 9 | new result |", table)
        self.assertIn("| ocpdb | running | 0:00:00 | - | - | - |", table)
        self.assertIn("| writing | 1:01:01 |", table)
        self.assertNotIn("waiting", table)
        self.assertIn("waiting \\| long", self.collected.table(live=True))

    def test_kept_source_is_not_waiting(self):
        with tempfile.TemporaryDirectory() as directory:
            run.run_pipeline(
                Path(directory) / "out",
                Path(directory) / "work",
                now=NOW,
                units_per_euro=UNITS_PER_EURO,
                main_adapters=(
                    run.SourceAdapter("ndw", lambda *_: ([point(tariff("0.49"), source="ndw")], NOW)),
                    run.SourceAdapter("ocpdb", lambda *_: self.fail("read")),
                ),
                sfoe_adapter=None,
                keep=("ocpdb",),
            )
        table = self.collected.table()
        self.assertIn("| ocpdb | kept | - | - | - | kept |", table)
        self.assertNotIn("waiting", table)
        self.assertRegex(self.collected.title(), r"^1 of 1 sources read, .*, kept: ocpdb$")
        self.assertRegex(self.collected.title("success"), r"^success after .*, kept: ocpdb$")

    def test_no_log_line_holds_a_workflow_command(self):
        self.log("ndw", "name ##[error]made up\r\n::error::more")
        [line] = self.collected.lines
        self.assertNotIn("##[", line)
        self.assertNotIn("\n", line)
        self.assertIn("name ## [error]made up ::error::more", line)

    def test_requests_of_the_check_run(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.command, self.path, self.headers["Authorization"], json.loads(body)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id": 5}')

            do_PATCH = do_POST

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/check-runs"

        send = progress._send("secret-token")
        with patch.dict("os.environ", {"no_proxy": "127.0.0.1"}):
            self.assertEqual({"id": 5}, send("POST", url, {"name": "n"}))
            send("PATCH", f"{url}/5", {"status": "completed"})

        self.assertEqual(
            [
                ("POST", "/check-runs", "Bearer secret-token", {"name": "n"}),
                ("PATCH", "/check-runs/5", "Bearer secret-token", {"status": "completed"}),
            ],
            requests,
        )

    def test_pipeline_reports_each_source(self):
        def good(_directory, _problems, _now):
            return [point(tariff("0.49"), source="ndw")], NOW

        def failing(_directory, _problems, _now):
            raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as directory:
            run.run_pipeline(
                Path(directory) / "out",
                Path(directory) / "work",
                now=NOW,
                units_per_euro=UNITS_PER_EURO,
                main_adapters=(run.SourceAdapter("ndw", good), run.SourceAdapter("ocpdb", failing)),
                sfoe_adapter=None,
            )
        table = self.collected.table()
        self.assertRegex(table, r"\| ndw \| done \| 0:00:0\d \| 1 \| 1 \| first result \|")
        self.assertRegex(table, r"\| ocpdb \| failed \| 0:00:0\d \| - \| - \| source failed \(RuntimeError: boom\) \|")

    def test_partial_result_is_shown_in_the_row_of_its_source(self):
        def fetch(_directory, _problems, _now):
            points = [point(tariff("0.49"), source="ocpdb", sub_source="datex2_enbw")]
            return {"datex2_enbw": points, "datex2_ewe": RuntimeError("boom"), "datex2_taubert": RuntimeError("late")}, NOW

        adapter = run.SourceAdapter("ocpdb", fetch, parts=("datex2_enbw", "datex2_ewe", "datex2_taubert"))
        with tempfile.TemporaryDirectory() as directory:
            run.run_pipeline(
                Path(directory) / "out",
                Path(directory) / "work",
                now=NOW,
                units_per_euro=UNITS_PER_EURO,
                main_adapters=(adapter,),
                sfoe_adapter=None,
            )
        reason = "1 of 3 parts: first result; source failed: datex2_ewe, datex2_taubert"
        self.assertRegex(
            self.collected.table(), rf"\| ocpdb \| partial \| 0:00:0\d \| 1 \| 1 \| {reason} \|"
        )
        self.assertIn("1 of 2 sources read", self.collected.title())
        self.assertTrue(any("[ocpdb] 1 of 3 parts read in" in line for line in self.collected.lines))

    def test_downloads_count_for_the_source_of_their_thread(self):
        thread = threading.Thread(target=lambda: self.log("download", "1.00 MB"), name="ndw")
        thread.start()
        thread.join()
        self.assertEqual("1.00 MB", self.collected.sources["ndw"].message)
        self.assertIn("[ndw] 1.00 MB", self.collected.lines[-1])


class MainProgressTest(unittest.TestCase):
    def run_main(self, *arguments: str, environment: dict[str, str]) -> str:
        def pipeline(*_args, **_kwargs):
            logging.getLogger("ev_price_data.run").info("working\non it")
            return run.RunSummary(Report(), None, 0, 0, {}, [])

        with (
            patch.dict("os.environ", environment),
            patch.object(run, "run_pipeline", pipeline),
            patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            self.assertEqual(0, run.main(["--output", "unused", *arguments]))
        return out.getvalue()

    def test_lines_and_step_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "summary"
            out = self.run_main("--sources", "ndw", environment={"GITHUB_STEP_SUMMARY": str(file)})
            self.assertRegex(out, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ \+0:00:0\d \[run\] working on it\n$")
            self.assertIn("| ndw | waiting |", file.read_text("utf-8"))
        self.assertEqual([], logging.getLogger("ev_price_data").handlers)

    def test_no_check_run_without_the_option(self):
        with patch.object(progress, "check_run") as check_run:
            self.run_main(environment={**ENVIRONMENT, "GITHUB_STEP_SUMMARY": "", "GITHUB_OUTPUT": ""})
        check_run.assert_not_called()

    def test_the_option_publishes_and_completes(self):
        sent = []

        def send(method, url, body):
            sent.append(body)
            return {"id": 1}

        with patch.object(progress, "_send", lambda _token: send):
            out = self.run_main(
                "--progress-check", environment={**ENVIRONMENT, "GITHUB_STEP_SUMMARY": "", "GITHUB_OUTPUT": ""}
            )
        self.assertEqual("success", sent[-1]["conclusion"])
        self.assertNotIn("secret-token", out)

    def test_conclusion_and_check_run_id_for_every_way_a_run_ends(self):
        def returns(*errors):
            return lambda *_args, **_kwargs: run.RunSummary(Report(errors=list(errors)), None, 0, 0, {}, [])

        def raises(error):
            def pipeline(*_args, **_kwargs):
                raise error

            return pipeline

        for name, pipeline, outcome, conclusion in (
            ("success", returns(), 0, "success"),
            ("report errors", returns("bad"), 1, "failure"),
            ("previous state", raises(run.PreviousStateError("gone")), 1, "failure"),
            ("crash", raises(RuntimeError("boom")), RuntimeError, "failure"),
        ):
            sent = []

            def send(method, url, body):
                sent.append(body)
                return {"id": 31}

            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                outputs = Path(directory) / "outputs"
                environment = {**ENVIRONMENT, "GITHUB_STEP_SUMMARY": "", "GITHUB_OUTPUT": str(outputs)}
                with (
                    patch.dict("os.environ", environment),
                    patch.object(run, "run_pipeline", pipeline),
                    patch.object(progress, "_send", lambda _token: send),
                    patch("sys.stdout", new_callable=io.StringIO),
                ):
                    if outcome is RuntimeError:
                        with self.assertRaises(RuntimeError):
                            run.main(["--output", "unused", "--progress-check"])
                    else:
                        self.assertEqual(outcome, run.main(["--output", "unused", "--progress-check"]))
                self.assertEqual(conclusion, sent[-1]["conclusion"])
                self.assertIn("check_run_id=31", outputs.read_text("utf-8").splitlines())

    def test_unwritable_summary_does_not_fail_the_run(self):
        with patch.object(progress.Progress, "table", side_effect=ValueError("broken")):
            with tempfile.TemporaryDirectory() as directory, self.assertLogs("ev_price_data.run", "WARNING"):
                sent = []

                def send(method, url, body):
                    sent.append(body)
                    return {"id": 1}

                environment = {**ENVIRONMENT, "GITHUB_STEP_SUMMARY": str(Path(directory) / "s"), "GITHUB_OUTPUT": ""}
                # The check run has its own table.
                with patch.object(progress.CheckRun, "_publish", lambda _self, conclusion=None: sent.append(conclusion)):
                    self.run_main("--progress-check", environment=environment)
        self.assertEqual("success", sent[-1])


if __name__ == "__main__":
    unittest.main()
