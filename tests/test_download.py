import gzip
import re
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest import mock
from urllib.error import HTTPError

from ev_price_data.download import (
    ATTEMPTS,
    LONGEST_PAUSE_SECONDS,
    TIMEOUT_SECONDS,
    USER_AGENT,
    DownloadError,
    download,
)
from ev_price_data.sources import czechia, italy

type Answer = tuple[int, dict[str, str], bytes]
COMPLETE: Answer = (200, {}, b"content")


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.answers: list[Answer] = []
        self.agents: list[str | None] = []
        self.encodings: list[str | None] = []
        self.pauses: list[float] = []
        self.bodies: list[bytes] = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.agents.append(self.headers["User-Agent"])
                test.encodings.append(self.headers["Accept-Encoding"])
                status, headers, body = test.answers.pop(0)
                self.send_response(status)
                for name, value in ({"Content-Length": str(len(body))} | headers).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                test.bodies.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.do_GET()

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_port}/file"
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.target = Path(directory.name, "file.csv")

    def download(self, *answers: Answer, **options) -> None:
        self.answers[:] = answers
        download(self.url, self.target, sleep=self.pauses.append, **options)

    def test_file_and_user_agent(self):
        self.download(COMPLETE)
        self.assertEqual(b"content", self.target.read_bytes())
        self.assertEqual([USER_AGENT], self.agents)
        self.assertEqual([], self.pauses)

    def test_redirect_is_followed(self):
        self.download((302, {"Location": "/other"}, b""), COMPLETE)
        self.assertEqual(b"content", self.target.read_bytes())

    def test_requested_pause_is_kept(self):
        date = format_datetime(datetime.now(UTC) + timedelta(seconds=60), usegmt=True)
        self.download((429, {"Retry-After": "7"}, b""), (503, {"Retry-After": date}, b""), COMPLETE)
        self.assertEqual(7, self.pauses[0])
        self.assertAlmostEqual(60, self.pauses[1], delta=5)

    def test_retries_and_the_finished_download_are_logged_without_the_query(self):
        self.url += "?key=secret"
        with self.assertLogs("ev_price_data.download", "INFO") as logs:
            self.download((429, {"Retry-After": "7"}, b""), COMPLETE)
        retry, done = [record.getMessage() for record in logs.records]
        self.assertEqual("127.0.0.1/file: retry in 7 s, status 429, HTTP Error 429: Too Many Requests", retry)
        self.assertRegex(done, r"^127\.0\.0\.1/file: 0\.00 MB in \d+\.\d s$")

    def test_pauses_grow_without_request_from_the_server(self):
        self.download((500, {}, b""), (502, {"Retry-After": "soon"}, b""), COMPLETE)
        self.assertEqual([5, 10], self.pauses)

    def test_attempts_are_limited(self):
        with self.assertRaises(DownloadError):
            self.download(*[(503, {}, b"")] * (ATTEMPTS + 1))
        self.assertEqual(1, len(self.answers))
        self.assertEqual(ATTEMPTS - 1, len(self.pauses))

    def test_too_long_pause_ends_the_download(self):
        with self.assertRaises(DownloadError):
            self.download((429, {"Retry-After": str(LONGEST_PAUSE_SECONDS + 1)}, b""), COMPLETE)
        self.assertEqual([], self.pauses)

    def test_other_errors_are_not_repeated(self):
        with self.assertRaises(DownloadError) as raised:
            self.download((404, {}, b""), COMPLETE)
        self.assertEqual(404, raised.exception.status)
        self.assertEqual(1, len(self.answers))

    def test_status_of_the_last_attempt_is_reported(self):
        with self.assertRaises(DownloadError) as raised:
            self.download(*[(503, {}, b"")] * ATTEMPTS)
        self.assertEqual(503, raised.exception.status)

    def test_body_and_requested_pause_of_the_last_answer_are_reported(self):
        for answers, expected in (
            ([(504, {"Retry-After": "10"}, b"too busy " + b"x" * 10000)], ("too busy " + "x" * 4087, 10)),
            ([(404, {}, b"gone")], ("gone", None)),
            ([(503, {"Retry-After": "7"}, b"first"), (503, {}, b"")], ("", None)),
        ):
            with self.subTest(expected[1]), self.assertRaises(DownloadError) as raised:
                self.download(*answers, attempts=len(answers))
            self.assertEqual(expected, (raised.exception.body, raised.exception.requested_pause))

    def test_body_that_cannot_be_read_is_empty(self):
        broken = mock.patch.object(HTTPError, "read", create=True, side_effect=ConnectionResetError)
        with broken, self.assertRaises(DownloadError) as raised:
            self.download((503, {}, b"body"), attempts=1)
        self.assertEqual((503, ""), (raised.exception.status, raised.exception.body))

    def test_form_and_own_user_agent_are_sent_again(self):
        self.download((503, {}, b""), COMPLETE, data=b"data=query", user_agent="own/1.0")
        self.assertEqual([b"data=query"] * 2, self.bodies)
        self.assertEqual(["own/1.0"] * 2, self.agents)
        self.download(COMPLETE)
        self.assertEqual(USER_AGENT, self.agents[-1])

    def test_fewer_attempts(self):
        with self.assertRaises(DownloadError) as raised:
            self.download((503, {}, b""), (503, {}, b""), COMPLETE, attempts=2)
        self.assertEqual(503, raised.exception.status)
        self.assertEqual([5], self.pauses)

    def test_timeout_outlasts_the_time_limit_of_the_overpass_queries(self):
        for query in (*italy.QUERIES, *czechia.QUERIES):
            [limit] = re.findall(r"\[timeout:(\d+)\]", query)
            self.assertGreater(TIMEOUT_SECONDS, int(limit))

    def test_incomplete_file_is_loaded_again(self):
        self.download((200, {"Content-Length": "100"}, b"part"), COMPLETE)
        self.assertEqual(b"content", self.target.read_bytes())

    def test_compressed_answer_is_unpacked(self):
        content = b"content " * 1000
        packed = gzip.compress(content)
        with self.assertLogs("ev_price_data.download", "INFO") as logs:
            self.download((200, {"Content-Encoding": "gzip"}, packed), compressed=True)
        self.assertEqual(content, self.target.read_bytes())
        self.assertEqual(["gzip"], self.encodings)
        self.assertIn(f"0.01 MB ({len(packed) / 1e6:.2f} MB transferred)", logs.output[0])
        self.assertEqual([self.target], list(self.target.parent.iterdir()))

    def test_uncompressed_answer_is_taken_as_it_is(self):
        self.download(COMPLETE, compressed=True)
        self.assertEqual(b"content", self.target.read_bytes())

    def test_compression_is_only_requested_on_demand(self):
        packed = gzip.compress(b"content")
        self.download((200, {"Content-Encoding": "gzip"}, packed))
        self.assertEqual(packed, self.target.read_bytes())
        self.assertEqual(["identity"], self.encodings)

    def test_broken_compressed_answer_is_loaded_again(self):
        packed = gzip.compress(b"content")
        encoding = {"Content-Encoding": "gzip"}
        for name, headers, body in (
            ("cut off connection", encoding | {"Content-Length": str(len(packed))}, packed[:-4]),
            ("cut off stream", encoding, packed[:-4]),
            ("damaged checksum", encoding, packed[:-8] + bytes(8)),
            ("damaged data", encoding, packed[:10] + b"\xff" * 8),
            ("not gzip", encoding, b"content"),
            ("empty", encoding, b""),
        ):
            with self.subTest(name):
                self.target.unlink(missing_ok=True)
                self.download((200, headers, body), (200, encoding, packed), compressed=True)
                self.assertEqual(b"content", self.target.read_bytes())
                self.assertEqual([], self.answers)
                self.assertEqual([self.target], list(self.target.parent.iterdir()))

    def test_unpacked_size_is_limited(self):
        self.target.write_bytes(b"previous")
        answer = (200, {"Content-Encoding": "gzip"}, gzip.compress(b"x" * 101))
        with mock.patch("ev_price_data.download.MAX_UNPACKED_BYTES", 100), self.assertRaises(DownloadError):
            self.download(answer, attempts=1, compressed=True)
        self.assertEqual(b"previous", self.target.read_bytes())
        self.assertEqual([self.target], list(self.target.parent.iterdir()))

    def test_failure_keeps_the_previous_file(self):
        self.target.write_bytes(b"previous")
        with self.assertRaises(DownloadError):
            self.download((404, {}, b""))
        self.assertEqual([self.target], list(self.target.parent.iterdir()))
        self.assertEqual(b"previous", self.target.read_bytes())


if __name__ == "__main__":
    unittest.main()
