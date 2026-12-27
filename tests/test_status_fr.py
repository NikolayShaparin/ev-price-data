import contextlib
import io
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest import mock

from ev_price_data import status_fr
from ev_price_data.download import download
from ev_price_data.sources import france

STATIC_HEADER = "id_pdc_itinerance,nom_operateur,coordonneesXY\n"
DYNAMIC_HEADER = "id_pdc_itinerance,etat_pdc,occupation_pdc,horodatage\n"
NOW = datetime(2026, 12, 25, 18, 30, 0, tzinfo=UTC)


def static_text(*points: tuple[str, str]) -> str:
    return STATIC_HEADER + "".join(f'{i},{operator},"[2.3522, 48.8566]"\n' for i, operator in points)


def dynamic_text(*rows: tuple[str, str, datetime | None]) -> str:
    return DYNAMIC_HEADER + "".join(f"{i},en_service,{occupation},{t or ''}\n" for i, occupation, t in rows)


STATIC = static_text(("FRTSLE1", "Tesla"), ("FREXAE1", "Example"))
DYNAMIC = dynamic_text(("FRTSLE1", "libre", NOW), ("FREXAE1", "libre", NOW))


class StatusFrTest(unittest.TestCase):
    def test_status_mapping(self) -> None:
        self.assertEqual(status_fr.map_status("en_service", "libre"), "f")
        self.assertEqual(status_fr.map_status("en_service", "occupe"), "o")
        self.assertEqual(status_fr.map_status("en_service", "reserve"), "o")
        self.assertEqual(status_fr.map_status("hors_service", "libre"), "x")
        self.assertEqual(status_fr.map_status("hors_service", "inconnu"), "x")
        self.assertEqual(status_fr.map_status("inconnu", "inconnu"), "u")
        self.assertEqual(status_fr.map_status("en_service", "inconnu"), "u")

    def test_tesla_detection_uses_id_prefix_or_operator_name(self) -> None:
        self.assertTrue(status_fr.is_tesla_point("FRTSLE123", "Other"))
        self.assertTrue(status_fr.is_tesla_point("FRABC123", "Tesla"))
        self.assertTrue(status_fr.is_tesla_point("FRABC123", "Tesla France"))
        self.assertFalse(status_fr.is_tesla_point("FRABC123", "Allego"))
        self.assertFalse(status_fr.is_tesla_point("FREXAMPLE", "Tesla-Park"))

    def test_build_and_write_tiles(self) -> None:
        delivered = datetime(2026, 12, 25, 18, 30, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            static_csv = root / "static.csv"
            dynamic_csv = root / "dynamic.csv"
            static_csv.write_text(
                "id_pdc_itinerance,nom_operateur,coordonneesXY\n"
                "FR*TSL*E001,Tesla,\"[2.3522, 48.8566]\"\n"
                "FR*EXA*E001,Example,\"[2.3525, 48.8567]\"\n"
                "FR*BAD*E001,Bad,not-coords\n",
                encoding="utf-8",
            )
            dynamic_csv.write_text(
                "id_pdc_itinerance,etat_pdc,occupation_pdc,horodatage\n"
                "FRTSLE001,en_service,libre,2026-12-25 18:10:00+00:00\n"
                "FR*EXA*E001,hors_service,libre,2026-12-25 17:00:00+00:00\n"
                "FR*EXA*E001,en_service,libre,2026-12-25 17:05:00+00:00\n"
                "FR*MISS*E001,en_service,libre,2026-12-25 17:05:00+00:00\n",
                encoding="utf-8",
            )

            positions = status_fr.read_static_positions(static_csv)
            self.assertEqual(len(positions), 2)
            tiles, stats = status_fr.build_tiles(dynamic_csv, positions, delivered)
            self.assertEqual(stats["points"], 2)
            self.assertEqual(stats["tesla"], 1)
            self.assertEqual(stats["duplicate"], 1)
            self.assertEqual(stats["no_position"], 1)

            out = root / "out"
            index = status_fr.write_tiles(out, tiles, delivered)
            self.assertEqual(index["schema"], 1)
            self.assertEqual(index["delivered"], "2026-12-25T18:30:00Z")
            self.assertEqual(index["points"], 2)
            self.assertEqual(index["changes"], "Converted to map tiles and reduced to the status of each point.")
            self.assertEqual(json.loads((out / "index.json").read_text(encoding="utf-8")), index)
            self.assertEqual(len(index["tiles"]), 1)

            tile_data = json.loads((out / index["tiles"][0]).read_text(encoding="utf-8"))
            self.assertEqual(tile_data["schema"], 1)
            self.assertEqual(tile_data["delivered"], "2026-12-25T18:30:00Z")
            by_id = {p["id"]: p for p in tile_data["points"]}
            self.assertEqual(by_id["FRTSLE001"]["s"], "f")
            self.assertEqual(by_id["FRTSLE001"]["tsl"], 1)
            self.assertEqual(by_id["FRTSLE001"]["t"], "2026-12-25T18:10:00Z")
            self.assertEqual(by_id["FR*EXA*E001"]["s"], "x")
            self.assertNotIn("tsl", by_id["FR*EXA*E001"])

    def test_old_status_is_retired_for_tesla_and_not_free_for_others(self) -> None:
        old, recent = NOW - timedelta(days=31), NOW - timedelta(days=29)
        with tempfile.TemporaryDirectory() as tmp:
            static_csv, dynamic_csv = Path(tmp, "static.csv"), Path(tmp, "dynamic.csv")
            names = ["FRTSLOLD", "FRTSLOLDBUSY", "FRTSLNEW", "FREXAOLD", "FREXAOLDBUSY", "FREXANEW"]
            names += ["FREXANOTIME", "FREXAFUTURE"]
            static_csv.write_text(static_text(*((n, "Tesla" if "TSL" in n else "Example") for n in names)), "utf-8")
            dynamic_csv.write_text(
                dynamic_text(
                    ("FRTSLOLD", "libre", old),
                    ("FRTSLOLDBUSY", "occupe", old),
                    ("FRTSLNEW", "libre", recent),
                    ("FREXAOLD", "libre", old),
                    ("FREXAOLDBUSY", "occupe", old),
                    ("FREXANEW", "libre", recent),
                    ("FREXANOTIME", "libre", None),
                    ("FREXAFUTURE", "libre", NOW + timedelta(days=1)),
                ),
                "utf-8",
            )
            tiles, stats = status_fr.build_tiles(dynamic_csv, status_fr.read_static_positions(static_csv), NOW)
        points = {p["id"]: p for entries in tiles.values() for p in entries}
        self.assertEqual(
            {i: p["s"] for i, p in points.items()},
            {
                "FRTSLNEW": "f",
                "FREXAOLD": "u",
                "FREXAOLDBUSY": "o",
                "FREXANEW": "f",
                "FREXANOTIME": "u",
                "FREXAFUTURE": "u",
            },
        )
        self.assertNotIn("t", points["FREXAFUTURE"])
        self.assertEqual(stats["retired"], 2)

    def test_delivery_is_the_newest_change_but_not_after_the_response(self) -> None:
        stopped = NOW - timedelta(hours=3)
        cases = [
            ([stopped - timedelta(days=1), stopped], stopped),
            ([stopped, NOW + timedelta(days=1)], stopped),
            ([NOW + timedelta(minutes=2)], NOW),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "dynamic.csv")
            for changes, expected in cases:
                path.write_text(dynamic_text(*(("FREXAE1", "libre", c) for c in changes)), "utf-8")
                self.assertEqual(status_fr.delivery_time(path, NOW), expected)
            path.write_text(dynamic_text(("FREXAE1", "libre", None)), "utf-8")
            with self.assertRaises(status_fr.InputError):
                status_fr.delivery_time(path, NOW)


class StatusFrRunTest(unittest.TestCase):
    """Whole runs against a local server."""

    def setUp(self) -> None:
        self.answers = {"/static": STATIC.encode(), "/dynamic": DYNAMIC.encode()}
        self.requests: list[str] = []
        self.date: str | None = "Fri, 25 Dec 2026 18:40:00 GMT"
        self.missing_bytes = 0
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.requests.append(self.path)
                body = test.answers[self.path]
                self.send_response_only(200)
                if test.date:
                    self.send_header("Date", test.date)
                missing = test.missing_bytes if self.path == "/dynamic" else 0
                self.send_header("Content-Length", str(len(body) + missing))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        for target, name, value in (
            (france, "POINTS_URL", f"{url}/static"),
            (status_fr, "DYNAMIC_URL", f"{url}/dynamic"),
            (status_fr, "download", partial(download, sleep=lambda _: None)),
            (status_fr, "MIN_STATIC_POSITIONS", 2),
            (status_fr, "MIN_JOINED_POINTS", 2),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cache = Path(directory.name, "cache", "static.csv")
        self.output = Path(directory.name, "out")

    def run_main(self) -> int:
        with contextlib.redirect_stderr(io.StringIO()):
            return status_fr.main(["--output", str(self.output), "--static-csv", str(self.cache)])

    def delivered(self) -> str:
        return json.loads((self.output / "index.json").read_text("utf-8"))["delivered"]

    def assert_nothing_written(self) -> None:
        self.assertEqual(self.run_main(), 1)
        self.assertFalse(self.output.exists())

    def test_complete_files_are_published_with_the_time_of_the_data(self) -> None:
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.delivered(), "2026-12-25T18:30:00Z")
        self.assertEqual(self.cache.read_bytes(), STATIC.encode())

    def test_response_without_date(self) -> None:
        self.date = None
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.delivered(), "2026-12-25T18:30:00Z")

    def test_cut_off_download_is_repeated_and_publishes_nothing(self) -> None:
        self.missing_bytes = 100
        self.assert_nothing_written()
        self.assertEqual(self.requests.count("/dynamic"), 4)

    def test_junk_static_file_is_not_cached(self) -> None:
        for junk in (b"<html>error</html>\n", b"", STATIC_HEADER.encode(), b"\xff\xfe\x00junk"):
            self.answers["/static"] = junk
            self.assert_nothing_written()
            self.assertEqual(list(self.cache.parent.iterdir()), [])

    def test_unusable_cached_static_file_is_downloaded_again(self) -> None:
        self.cache.parent.mkdir()
        self.cache.write_text("<html>error</html>\n", "utf-8")
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.cache.read_bytes(), STATIC.encode())

    def test_junk_or_too_small_dynamic_file_publishes_nothing(self) -> None:
        for junk in (
            "",
            "<html>error</html>\n",
            DYNAMIC_HEADER,
            "id_pdc_itinerance,horodatage\nFRTSLE1,2026-12-25 18:30:00+00:00\n",
            dynamic_text(("FRTSLE1", "libre", NOW)),
        ):
            self.answers["/dynamic"] = junk.encode()
            self.assert_nothing_written()

    def test_low_join_rate_publishes_nothing(self) -> None:
        unknown = [(f"FRNEWE{n}", "libre", NOW) for n in range(3)]
        self.answers["/dynamic"] = (DYNAMIC + dynamic_text(*unknown).removeprefix(DYNAMIC_HEADER)).encode()
        self.assert_nothing_written()


if __name__ == "__main__":
    unittest.main()
