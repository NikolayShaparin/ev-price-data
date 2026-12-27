"""Germany: the charging register of the Bundesnetzagentur, without prices.

CC BY 4.0, credit "Bundesnetzagentur.de". One CSV file of about 60 MB, updated about once a month, with a row per
charging unit and up to six charging points in each. It lists only units whose operators have completed their
notification, and it has no live status.
"""

import csv
import html
import math
import os
import re
from collections import Counter
from collections.abc import Iterator, Mapping
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..download import DownloadError, download
from ..model import ChargingPoint, Current, normalise_evse_id
from ..outline import is_inside_or_near
from .germany_outline import OUTLINE

SOURCE = "bnetza"
PAGE_URL = (
    "https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/E-Mobilitaet/Ladesaeulenkarte/start.html"
)
"""Links to the current file, whose name contains its date."""
FILE_HOST = "data.bundesnetzagentur.de"
TIME_ZONE = "Europe/Berlin"

_FILE_NAME = re.compile(r"Ladesaeulenregister_BNetzA_(\d{4}-\d{2}-\d{2})\.csv")
_LINK = re.compile(r"""href\s*=\s*["']([^"']+)["']""")
_UPDATED = re.compile(r"Letzte Aktualisierung vom:\s*(\d{2})\.(\d{2})\.(\d{4})")
_HEADER_LINES = 50
"""The column names follow a preamble, which is shorter than this."""
_FIRST_COLUMN = "Ladeeinrichtungs-ID"
_SLOTS = range(1, 7)
_COLUMNS = frozenset(
    (
        _FIRST_COLUMN,
        "Betreiber",
        "Anzeigename (Karte)",
        "Status",
        "Anzahl Ladepunkte",
        "Nennleistung Ladeeinrichtung [kW]",
        "Breitengrad",
        "Längengrad",
        "Standortbezeichnung",
        *(f"{name}{slot}" for slot in _SLOTS for name in ("Steckertypen", "Nennleistung Stecker", "EVSE-ID")),
    )
)
_IN_OPERATION = "In Betrieb"
_MAX_POINTS = 50
# The highest power in kW that is plausible for the plugs of a current, and for a point of unknown current.
_HIGHEST_KW = {Current.AC: 44, Current.DC: 2000, None: 2000}
# An EVSE ID: country, operator, "E", and a number of the operator's choice with at least one digit.
_EVSE_ID = re.compile(r"DE[A-Z0-9]{3}E(?=[A-Z]*[0-9])[A-Z0-9]{1,30}")
_EVSE_CHARACTERS = re.compile(r"[A-Za-z0-9* ._-]+")
_EVSE_SEPARATORS = re.compile(r"[;,/|\t\r\n]+")
# Some of Tesla's companies have names that are not recognised as Tesla's later.
_TESLA_COMPANY = re.compile(r"Tesla (Germany|Manufacturing)\b", re.IGNORECASE)
_BORDER_MARGIN_KM = 5
"""As for the other German source: more than the simplification of the outline."""


def download_files(directory: Path) -> Path:
    """Downloads the newest file that the page links to, under its own name."""
    page = directory / "page.html"
    try:
        download(PAGE_URL, page)
    except DownloadError as error:
        if error.status != 404:
            raise
        # The site can answer 404 for this address although the page exists. With a query it is found.
        download(f"{PAGE_URL}?r=1", page)
    links: list[tuple[date, str, str]] = []
    for link in _LINK.findall(page.read_text(encoding="utf-8", errors="replace")):
        url = html.unescape(link)
        try:
            address = urlsplit(url)
            name = address.path.rpartition("/")[2]
            match = _FILE_NAME.fullmatch(name)
            if address.scheme == "https" and address.netloc == FILE_HOST and match:
                links.append((date.fromisoformat(match[1]), url, name))
        except ValueError:
            continue
    if not links:
        raise ValueError(f"No link to the register file on {PAGE_URL}")
    _, url, name = max(links)
    target = directory / name
    download(url, target)
    return target


def data_time(path: Path) -> datetime:
    """The start of the day of the last update, as the file states it, or else as its name does."""
    with path.open(encoding="utf-8-sig", newline="") as file:
        for _, line in zip(range(_HEADER_LINES), file):
            if line.startswith(_FIRST_COLUMN):
                break
            if match := _UPDATED.search(line):
                return datetime(int(match[3]), int(match[2]), int(match[1]), tzinfo=ZoneInfo(TIME_ZONE))
    match = _FILE_NAME.fullmatch(path.name)
    if match is None:
        raise ValueError(f"No date in {path.name}")
    return datetime.fromisoformat(match[1]).replace(tzinfo=ZoneInfo(TIME_ZONE))


def read_points(path: Path, problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable charging points of units in operation, those of Tesla included.

    Rows and values that are left out or odd are counted in `problems` by reason. Of units that are listed twice,
    only the first is used. Raises ValueError if the format is not recognised, if the file is not complete, or if
    there is no usable point at all.
    """
    _require_final_line_break(path)
    updated = data_time(path)
    # Many units share their position, and testing it against the outline is slow.
    in_germany: dict[tuple[float, float], bool] = {}
    found = False
    # Position, operator and EVSE IDs of the units whose points all have an ID.
    seen: set[tuple[tuple[float, float], str | None, frozenset[str | None]]] = set()
    with path.open(encoding="utf-8-sig", newline="") as file:
        rows = csv.reader(file, delimiter=";", strict=True)
        try:
            columns = _column_names(rows)
            for cells in rows:
                if len(cells) != len(columns):
                    raise ValueError(
                        f"Not a complete file: {path.name}, line {rows.line_num} has {len(cells)} cells, "
                        f"not {len(columns)}"
                    )
                row = dict(zip(columns, cells))
                if row["Status"].strip() != _IN_OPERATION:
                    problems["row: not in operation"] += 1
                    continue
                position = _position(row)
                if position is None:
                    problems["row: unreadable position"] += 1
                    continue
                inside = in_germany.get(position)
                if inside is None:
                    inside = in_germany[position] = is_inside_or_near(OUTLINE, *position, _BORDER_MARGIN_KM)
                if not inside:
                    problems["row: position not in Germany"] += 1
                    continue
                points = list(_points(row, position, updated, problems))
                if all(point.evse_id is not None for point in points):
                    unit = (position, points[0].operator, frozenset(point.matching_id for point in points))
                    if unit in seen:
                        problems["point: its unit is listed twice"] += len(points)
                        continue
                    seen.add(unit)
                found = True
                yield from points
        except csv.Error as error:
            raise ValueError(f"Not a readable CSV file: {path.name}, line {rows.line_num}: {error}") from error
    if not found:
        raise ValueError(f"No charging point in {path.name}")


def _require_final_line_break(path: Path) -> None:
    """A file that was cut off usually ends within a line, even if that line still has all its cells."""
    with path.open("rb") as file:
        size = file.seek(0, os.SEEK_END)
        file.seek(max(size - 1, 0))
        if file.read(1) not in (b"\n", b"\r"):
            raise ValueError(f"Not a complete file: {path.name} does not end with a line break")


def _column_names(rows: Iterator[list[str]]) -> list[str]:
    for _, cells in zip(range(_HEADER_LINES), rows):
        if cells and cells[0] == _FIRST_COLUMN:
            if missing := _COLUMNS.difference(cells):
                raise ValueError(f"Columns missing: {', '.join(sorted(missing))}")
            return cells
    raise ValueError("No row with the column names")


def _position(row: Mapping[str, str]) -> tuple[float, float] | None:
    """None also if a coordinate has no decimal places: it was cut off, which moves the point by many kilometres."""
    latitude, longitude = _number(row["Breitengrad"]), _number(row["Längengrad"])
    if latitude is None or longitude is None or not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    if latitude.is_integer() or longitude.is_integer():
        return None
    return latitude, longitude


def _number(text: str) -> float | None:
    """Of a number with a decimal comma or point. None if it is none."""
    try:
        number = float(text.strip().rstrip(",").replace(",", "."))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _points(
    row: Mapping[str, str], position: tuple[float, float], updated: datetime, problems: Counter[str]
) -> Iterator[ChargingPoint]:
    """One point per charging point that the row states. Points beyond the described ones are like the last one."""
    slots = [
        (row[f"Steckertypen{n}"], row[f"Nennleistung Stecker{n}"], row[f"EVSE-ID{n}"])
        for n in _SLOTS
        if any(row[f"{name}{n}"].strip() for name in ("Steckertypen", "Nennleistung Stecker", "EVSE-ID"))
    ]
    text = row["Anzahl Ladepunkte"].strip()
    count = int(text) if len(text) <= 3 and text.isascii() and text.isdigit() else 0
    if not 1 <= count <= _MAX_POINTS:
        problems["row: implausible number of points"] += 1
        count = len(slots)
        if not count:
            return
    elif count != len(slots):
        problems["row: number of points differs from the described ones"] += 1
    slots = slots or [("", "", "")]
    slots = (slots + [(*slots[-1][:2], "")] * count)[:count]

    operator = row["Betreiber"].strip()
    if _TESLA_COMPANY.match(operator):
        operator = "Tesla"
    else:
        operator = row["Anzeigename (Karte)"].strip() or operator
    unit_kw = _number(row["Nennleistung Ladeeinrichtung [kW]"])
    used: set[str] = set()
    for plugs, power, ids in slots:
        current = _current(plugs)
        evse_id = _evse_id(ids, used)
        if ids.strip() and evse_id is None:
            problems["point: no usable EVSE ID"] += 1
        yield ChargingPoint(
            source=SOURCE,
            country="DE",
            time_zone=TIME_ZONE,
            latitude=position[0],
            longitude=position[1],
            point_id=row[_FIRST_COLUMN].strip() or None,
            evse_id=evse_id,
            operator=operator or None,
            site_name=row["Standortbezeichnung"].strip() or None,
            power_kw=_power(power, current, unit_kw, problems),
            current=current,
            updated=updated,
        )


def _current(plugs: str) -> Current | None:
    """DC if any of the plug types is."""
    kinds = {plug.strip().partition(" ")[0] for plug in plugs.split(";")}
    return Current.DC if "DC" in kinds else Current.AC if "AC" in kinds else None


def _power(text: str, current: Current | None, unit_kw: float | None, problems: Counter[str]) -> float | None:
    """The highest plausible one of the values, one per plug type, but not more than the unit can give."""
    values = [_number(part) for part in text.split(";")]
    plausible = [value for value in values if value is not None and 1 <= value <= _HIGHEST_KW[current]]
    if not plausible:
        problems["point: no plausible power"] += 1
        return None
    power = max(plausible)
    if unit_kw is not None and 1 <= unit_kw < power:
        problems["point: more power than its unit"] += 1
        return unit_kw
    return power


def _evse_id(text: str, used: set[str]) -> str | None:
    """The first ID in the field that has not been given to another point of the unit, without outer spaces."""
    for part in _EVSE_SEPARATORS.split(text):
        evse_id = part.strip()
        compact = normalise_evse_id(evse_id)
        if _EVSE_CHARACTERS.fullmatch(evse_id) and compact not in used and _EVSE_ID.fullmatch(compact or ""):
            used.add(compact)
            return evse_id
    return None
