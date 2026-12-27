import csv
import tempfile
import unittest
from collections import Counter
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ev_price_data.download import DownloadError
from ev_price_data.model import Current
from ev_price_data.sources import bnetza
from ev_price_data.tesla import is_operated_by_tesla

_COLUMNS = [
    "Ladeeinrichtungs-ID", "Betreiber", "Anzeigename (Karte)", "Status", "Anzahl Ladepunkte",
    "Nennleistung Ladeeinrichtung [kW]", "Breitengrad", "Längengrad", "Standortbezeichnung",
    *(f"{name}{n}" for n in range(1, 7) for name in ("Steckertypen", "Nennleistung Stecker", "EVSE-ID")),
]  # fmt: skip
_AC = "AC Typ 2 Steckdose"
_DC = "DC Fahrzeugkupplung Typ Combo 2 (CCS)"
_NAME = "Ladesaeulenregister_BNetzA_2026-12-08.csv"
_DAY = datetime(2026, 12, 8, tzinfo=ZoneInfo("Europe/Berlin"))


def _row(**changes: str) -> dict[str, str]:
    row = dict.fromkeys(_COLUMNS, "")
    row |= {
        "Ladeeinrichtungs-ID": "1",
        "Betreiber": "Beispiel GmbH",
        "Status": "In Betrieb",
        "Anzahl Ladepunkte": "1",
        "Nennleistung Ladeeinrichtung [kW]": "22",
        "Breitengrad": "52,520000",
        "Längengrad": "13,405000",
        "Steckertypen1": _AC,
        "Nennleistung Stecker1": "22",
    }
    return row | {key.replace("_", " "): value for key, value in changes.items()}


class BnetzaTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def _file(self, rows: list[dict[str, str]], columns: list[str] = _COLUMNS, updated: str = "08.12.2026") -> Path:
        path = self.directory / _NAME
        with path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.writer(file, delimiter=";")
            writer.writerow(["Ladesäulenregister Bundesnetzagentur"])
            writer.writerow([f"Letzte Aktualisierung vom: {updated}"])
            writer.writerow(columns)
            writer.writerows([row.get(column, "") for column in columns] for row in rows)
        return path

    def _read(self, *rows: dict[str, str]):
        problems: Counter[str] = Counter()
        return list(bnetza.read_points(self._file(list(rows)), problems)), problems

    def test_points_of_a_unit(self) -> None:
        row = _row(
            **{"Anzahl_Ladepunkte": "2", "Steckertypen2": f"{_DC}; DC CHAdeMO", "EVSE-ID2": "DE*ABC*E12*2"},
            Standortbezeichnung="Hof\nhinten",
        )
        row |= {"Nennleistung Stecker2": "150; 50", "Nennleistung Ladeeinrichtung [kW]": "100"}
        row["Anzeigename (Karte)"] = "Beispiel"
        points, problems = self._read(row)
        self.assertEqual([(p.current, p.power_kw) for p in points], [(Current.AC, 22), (Current.DC, 100)])
        self.assertEqual([p.evse_id for p in points], [None, "DE*ABC*E12*2"])
        first = points[0]
        self.assertEqual(
            (first.source, first.country, first.operator, first.point_id, first.updated, first.tariffs),
            ("bnetza", "DE", "Beispiel", "1", _DAY, ()),
        )
        self.assertEqual((first.latitude, first.longitude), (52.52, 13.405))
        self.assertEqual(problems, {"point: more power than its unit": 1})

    def test_evse_ids(self) -> None:
        for text, expected in (
            (" DE*ABC*E001\t", "DE*ABC*E001"),
            ("\nDEABCE001\nDEABCE002", "DEABCE001"),
            ("Noch nicht bekannt; DE-ABC-E7", "DE-ABC-E7"),
            ("DEABC", None),
            ("E7JFZ", None),
            ("Seriennummer 23BZ3224B", None),
        ):
            with self.subTest(text):
                self.assertEqual(self._read(_row(**{"EVSE-ID1": text}))[0][0].evse_id, expected)

    def test_number_of_points(self) -> None:
        points, problems = self._read(_row(Anzahl_Ladepunkte="8", **{"EVSE-ID1": "DEABCE1"}))
        self.assertEqual([p.evse_id for p in points], ["DEABCE1"] + [None] * 7)
        self.assertEqual({p.power_kw for p in points}, {22})
        self.assertEqual(problems["row: number of points differs from the described ones"], 1)
        points, problems = self._read(_row(Anzahl_Ladepunkte="x"))
        self.assertEqual((len(points), problems["row: implausible number of points"]), (1, 1))

    def test_implausible_power(self) -> None:
        points, problems = self._read(_row(**{"Nennleistung_Stecker1": "22000"}))
        self.assertIsNone(points[0].power_kw)
        self.assertEqual(problems["point: no plausible power"], 1)

    def test_skipped_rows(self) -> None:
        points, problems = self._read(
            _row(Status="In Wartung"),
            _row(Breitengrad="unbekannt"),
            _row(Breitengrad="48,8566", Längengrad="2,3522"),
            _row(),
        )
        self.assertEqual(len(points), 1)
        self.assertEqual(
            problems,
            {"row: not in operation": 1, "row: unreadable position": 1, "row: position not in Germany": 1},
        )

    def test_coordinates_without_decimal_places(self) -> None:
        for latitude, longitude in (("52", "13,405000"), ("52,520000", "13"), ("52,", "13,405"), ("52,520", "13,0")):
            with self.subTest(latitude=latitude, longitude=longitude):
                points, problems = self._read(_row(Breitengrad=latitude, Längengrad=longitude), _row())
                self.assertEqual((len(points), problems), (1, {"row: unreadable position": 1}))
        points, problems = self._read(_row(Breitengrad="52,5", Längengrad="13,4,"))
        self.assertEqual(((points[0].latitude, points[0].longitude), problems), ((52.5, 13.4), {}))

    def test_a_unit_listed_twice(self) -> None:
        unit = {"Anzahl_Ladepunkte": "2", "Steckertypen2": _AC, "Nennleistung Stecker2": "22"}
        first = _row(**unit, **{"EVSE-ID1": "DE*ABC*E1", "EVSE-ID2": "DE*ABC*E2"})
        again = _row(**unit, **{"EVSE-ID1": "DEABCE2", "EVSE-ID2": "DEABCE1"}) | {"Ladeeinrichtungs-ID": "2"}
        points, problems = self._read(first, again)
        self.assertEqual([p.point_id for p in points], ["1", "1"])
        self.assertEqual(problems, {"point: its unit is listed twice": 2})

    def test_units_that_may_differ_are_kept(self) -> None:
        unit = _row(**{"EVSE-ID1": "DEABCE1"})
        for name, other, count in (
            ("position", unit | {"Breitengrad": "52,530000"}, 2),
            ("operator", unit | {"Betreiber": "Andere GmbH"}, 2),
            ("EVSE ID", unit | {"EVSE-ID1": "DEABCE2"}, 2),
            ("one more point", unit | {"Anzahl Ladepunkte": "2", "EVSE-ID2": "DEABCE2"}, 3),
        ):
            with self.subTest(name):
                self.assertEqual(len(self._read(unit, other)[0]), count)
        for name, row, count in (
            ("no IDs", _row(), 2),
            ("an ID missing", _row(Anzahl_Ladepunkte="2", **{"EVSE-ID1": "DEABCE1"}), 4),
        ):
            with self.subTest(name):
                points, problems = self._read(row, row)
                self.assertEqual(len(points), count)
                self.assertNotIn("point: its unit is listed twice", problems)

    def test_cut_file(self) -> None:
        complete = self._file([_row(), _row()]).read_bytes()
        for name, content in (
            ("within the last cell", self._file([_row(**{"EVSE-ID6": "DEABCE1"})]).read_bytes()[:-4]),
            ("no final line break", complete.rstrip(b"\r\n")),
            ("cells missing", complete[: complete.rindex(b";")] + b"\r\n"),
            ("cells too many", complete.rstrip(b"\r\n") + b";\r\n"),
            ("empty", b""),
        ):
            path = self.directory / _NAME
            path.write_bytes(content)
            with self.subTest(name), self.assertRaisesRegex(ValueError, "Not a complete file"):
                list(bnetza.read_points(path, Counter()))

    def test_tesla_companies_are_recognised(self) -> None:
        for company in ("Tesla Germany GmbH", "Tesla Manufacturing Brandenburg SE"):
            with self.subTest(company):
                self.assertTrue(is_operated_by_tesla(self._read(_row(Betreiber=company))[0][0]))
        self.assertFalse(is_operated_by_tesla(self._read(_row(Betreiber="Tesla-Car-Rent"))[0][0]))

    def test_unknown_format(self) -> None:
        missing = [c for c in _COLUMNS if c != "EVSE-ID6"]
        for name, path in (
            ("column missing", lambda: self._file([_row()], missing)),
            ("no column names", lambda: self._file([_row()], ["ID"])),
            ("no rows", lambda: self._file([])),
            ("nothing in operation", lambda: self._file([_row(Status="aktiv")])),
        ):
            with self.subTest(name), self.assertRaises(ValueError):
                list(bnetza.read_points(path(), Counter()))

    def test_data_time(self) -> None:
        self.assertEqual(bnetza.data_time(self._file([], updated="08.12.2026")), _DAY)
        self.assertEqual(bnetza.data_time(self._file([], updated="")), _DAY)

    def test_newest_link_of_the_right_host(self) -> None:
        base = "https://data.bundesnetzagentur.de/x/Ladesaeulenregister_BNetzA_"
        page = "".join(
            f'<a href="{url}">'
            for url in (
                f"{base}2026-11-01.csv",
                f"{base}2026-12-08.csv",
                f"{base}2027-01-01.xlsx",
                "https://example.org/Ladesaeulenregister_BNetzA_2027-01-01.csv",
                "http://data.bundesnetzagentur.de/Ladesaeulenregister_BNetzA_2027-01-01.csv",
            )
        )
        requested: list[str] = []

        def fake(url: str, target: Path) -> None:
            requested.append(url)
            target.write_text(page, encoding="utf-8")

        with patch.object(bnetza, "download", fake):
            path = bnetza.download_files(self.directory)
        self.assertEqual(path.name, _NAME)
        self.assertEqual(requested, [bnetza.PAGE_URL, f"{base}2026-12-08.csv"])

    def test_page_that_is_not_found_is_asked_with_a_query(self) -> None:
        link = f"https://data.bundesnetzagentur.de/x/{_NAME}"
        for status, expected in (
            (404, [bnetza.PAGE_URL, f"{bnetza.PAGE_URL}?r=1", link]),
            (403, [bnetza.PAGE_URL]),
            (None, [bnetza.PAGE_URL]),
        ):
            requested: list[str] = []

            def fake(url: str, target: Path) -> None:
                requested.append(url)
                if url == bnetza.PAGE_URL:
                    raise DownloadError("failed", status)
                target.write_text(f'<a href="{link}">', encoding="utf-8")

            with self.subTest(status), patch.object(bnetza, "download", fake):
                if status == 404:
                    self.assertEqual(bnetza.download_files(self.directory).name, _NAME)
                else:
                    with self.assertRaises(DownloadError):
                        bnetza.download_files(self.directory)
                self.assertEqual(requested, expected)

    def test_page_without_link(self) -> None:
        def fake(url: str, target: Path) -> None:
            target.write_text("<html></html>", encoding="utf-8")

        with patch.object(bnetza, "download", fake), self.assertRaises(ValueError):
            bnetza.download_files(self.directory)


if __name__ == "__main__":
    unittest.main()
