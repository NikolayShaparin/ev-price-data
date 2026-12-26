"""The charging stations of OpenStreetMap, without prices, for the countries that are read from it.

Read from an Overpass API server. One query for all of a source is mostly refused by the busy server
or runs out of time, so it is asked in small parts, one after another. A country module states them
in a `CountrySource`. Price tags are not read, so the points have no tariffs. OpenStreetMap has no
live status either.
"""

import itertools
import json
import logging
import re
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from .. import ocpi
from ..download import LONGEST_PAUSE_SECONDS, DownloadError, download
from ..model import ChargingPoint, Current
from ..tesla import is_operated_by_tesla

# Run by the non-profit Private.coffee in Austria, free to use for any project. It asks for a User-Agent
# with the name of the project and a way to contact it, and prefers POST. No other server stands in
# for it: if it fails, the history of the source is used.
SERVER_URL = "https://overpass.private.coffee/api/interpreter"
USER_AGENT = "ev-price-data/1.0 (+https://github.com/NikolayShaparin/ev-price-data)"
# A busy server refuses a query at once, without running it, so asking again costs it little. A pause is
# never shorter than this, or than the server asks for.
_PAUSE = 10
# Patiently, after this many refusals the pauses become longer, to spare the server.
_QUICK_REFUSALS = 60
_SLOW_PAUSE = 60
# After any other failure the server may have run the query, which is expensive for it, so each part
# may fail in such a way only once more.
_OTHER_FAILURES = 2
_NEXT_PART_PAUSE = 2
# For all parts together.
_PATIENT_SECONDS = 3600
# The answer does not say to which area an element belongs, so each area is followed by a count,
# which separates the countries. It also shows that a part is complete.
_HEAD = "[out:json][timeout:60];"
_STATIONS = 'nwr["amenity"="charging_station"]'
_OUTPUT = "out meta center;out count;"


def area_query(countries: Sequence[str]) -> str:
    """The query for all stations of the countries, given by their ISO codes."""
    return _HEAD + "".join(
        f'area["ISO3166-1"="{country}"][admin_level=2];{_STATIONS}(area);{_OUTPUT}' for country in countries
    )


def strip_queries(country: str, latitudes: Sequence[float], west: float, east: float) -> tuple[str, ...]:
    """The queries for the stations of one country in strips of latitude, between the given edges."""
    return tuple(
        f'{_HEAD}area["ISO3166-1"="{country}"][admin_level=2]->.a;'
        f"{_STATIONS}({south},{west},{north},{east})(area.a);{_OUTPUT}"
        for south, north in itertools.pairwise(latitudes)
    )


# For each socket type its current and the highest power that is plausible for it, in kW.
_SOCKETS: dict[str, tuple[Current, float]] = {
    **dict.fromkeys(("type2", "type2_cable", "type3", "type3c", "tesla_destination", "tesla_standard"), (Current.AC, 44)),
    **dict.fromkeys(("type1", "type1_cable"), (Current.AC, 19.4)),
    **dict.fromkeys(("type3a", "type3a_cable", "scame"), (Current.AC, 7.4)),
    **dict.fromkeys(("schuko", "typee", "typel", "domestic"), (Current.AC, 4)),
    **dict.fromkeys(("cee_blue", "cee_red_16a", "cee_red_32a", "cee_red_63a", "cee_red_125a"), (Current.AC, 90)),
    **dict.fromkeys(("type2_combo", "type2_combo_cable", "ccs", "type1_combo", "chademo"), (Current.DC, 1000)),
    **dict.fromkeys(("tesla_supercharger", "tesla_supercharger_ccs", "nacs", "mcs"), (Current.DC, 1000)),
}
_CAR_SOCKETS = frozenset(
    "type1 type1_cable type2 type2_cable type2_combo type2_combo_cable type1_combo ccs chademo type3 type3c nacs"
    " tesla_destination tesla_standard tesla_supercharger tesla_supercharger_ccs".split()
)
_TWO_WHEELER_SOCKETS = ("bosch", "shimano", "ropd", "yamaha", "device", "usb")
_EBIKE_NAME = re.compile(r"\be-?bikes?\b|bike-energy", re.IGNORECASE)
_MAX_POINTS = 50
# Numbers that are more often a power in kW than a count.
_USUAL_POWERS = frozenset({11, 22, 43, 44, 50})
_POWER = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kw|kva|w)?", re.IGNORECASE)


def pause_after(error: DownloadError) -> float:
    """How long to leave the server alone before another source asks it, after one has failed with `error`.

    Raises DownloadError if the server asked for a longer pause than reading waits for.
    """
    requested = error.requested_pause or 0
    if requested > LONGEST_PAUSE_SECONDS:
        message = f"{SERVER_URL}: not asked, it asked for a pause of {requested:.0f} s"
        raise DownloadError(message, error.status, requested_pause=requested)
    return max(_PAUSE, requested)


@dataclass(frozen=True)
class _Element:
    country: str
    raw: Mapping[str, Any]
    tags: Mapping[str, str]


class _Skip(Exception):
    """The element cannot be used, for the reason given."""


@dataclass(frozen=True)
class CountrySource:
    """A source that reads the stations of its countries from OpenStreetMap."""

    source: str
    time_zone: str
    # There must be stations in this country. Another country of the source may have none.
    main_country: str
    # The countries and the query of each part.
    parts: tuple[tuple[tuple[str, ...], str], ...]
    # For all parts together, unless the server is asked patiently.
    seconds: float

    @property
    def queries(self) -> tuple[str, ...]:
        return tuple(query for _, query in self.parts)

    def download_files(
        self,
        directory: Path,
        others_done: threading.Event | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> list[Path]:
        """Reads all parts and returns the paths of their answers, in the order of `queries`.

        A part is checked when it arrives, and one that has arrived is not asked again. A part that is
        refused or fails is asked again later, until the time limit. With `others_done`, the server is
        asked patiently, but once that is set, only as long as the parts arrive. Raises DownloadError
        unless all parts arrive, with the pause that the server asked for in its last answer, if that failed.
        """
        queries = self.queries
        log = logging.getLogger(f"ev_price_data.{self.source}")
        targets = [directory / f"charging_stations_{number}.json" for number in range(1, len(queries) + 1)]
        address = urlsplit(SERVER_URL)
        name = f"{address.hostname}{address.path}"
        limit = self.seconds if others_done is None else _PATIENT_SECONDS
        end = clock() + limit
        waiting = deque(range(len(queries)))
        failures: Counter[int] = Counter()
        requests = refusals = 0
        problem: BaseException | None = None
        status: int | None = None
        asked: float | None = None

        def given_up(reason: object) -> DownloadError:
            arrived = len(queries) - len(waiting)
            message = f"{SERVER_URL}: {reason} ({arrived} of {len(queries)} parts arrived, {requests} requests)"
            return DownloadError(message, status, requested_pause=asked)

        while True:
            part = waiting.popleft()
            requests += 1
            started = clock()
            failed = False
            try:
                form = urlencode({"data": queries[part]}).encode("ascii")
                download(SERVER_URL, targets[part], data=form, user_agent=USER_AGENT, attempts=1)
                elements = len(_part(targets[part], self.parts[part][0], self.main_country)[1])
            except (DownloadError, ValueError) as error:
                failed = True
                waiting.append(part)
                requested, refused = 0.0, False
                problem, status, asked = error, None, None
                if isinstance(error, DownloadError):
                    problem, status = error.__cause__ or error, error.status
                    asked = error.requested_pause
                    requested = asked or 0
                    refused = status == 429 or (status == 504 and "too busy" in error.body.lower())
                if refused:
                    refusals += 1
                    final = False
                else:
                    failures[part] += 1
                    final = failures[part] == _OTHER_FAILURES or (status is not None and status < 500)
                if final or requested > LONGEST_PAUSE_SECONDS or (others_done is not None and others_done.is_set()):
                    raise given_up(problem) from problem
                # The part of the pause that is kept even if the other sources are read.
                least = pause = max(_PAUSE, requested)
                if refused and others_done is not None and refusals > _QUICK_REFUSALS:
                    pause = max(_SLOW_PAUSE, least)
            else:
                arrived = len(queries) - len(waiting)
                log.info(
                    "%s: part %d of %d arrived, %d elements, %.1f s, %d of %d parts read",
                    name, part + 1, len(queries), elements, clock() - started, arrived, len(queries),
                )  # fmt: skip
                if not waiting:
                    return targets
                asked = None
                least = pause = _NEXT_PART_PAUSE

            if clock() + pause > end:
                last = "" if problem is None else f", last problem: {problem}"
                raise given_up(f"not finished within {limit} s{last}") from problem
            if failed:
                log.info(
                    "%s: part %d of %d %s, retry in %.0f s, status %s, %s, %d of %d parts read, request %d",
                    name, part + 1, len(queries), "refused" if refused else "failed", pause,
                    "none" if status is None else status, problem, len(queries) - len(waiting), len(queries), requests,
                )  # fmt: skip
            if others_done is None or pause == least:
                sleep(pause)
            else:
                sleep(least)
                if others_done.wait(pause - least):
                    log.info("%s: the other sources are read, going on only as long as the parts arrive", name)

    def data_time(self, paths: Sequence[Path]) -> datetime:
        """The moment to which the data of all parts refers, that of the oldest one."""
        return self._answers(paths)[0]

    def read_points(self, paths: Sequence[Path], problems: Counter[str]) -> Iterator[ChargingPoint]:
        """All usable charging points of all parts, those of Tesla included.

        Elements that are left out are counted in `problems` by reason. Raises ValueError if a part is
        missing or not complete.
        """
        elements = self._answers(paths)[1]
        listed = {(e.raw.get("type"), e.raw.get("id")) for e in elements}
        for element in elements:
            try:
                yield from self._points(element, listed)
            except _Skip as reason:
                problems[str(reason)] += 1

    def _answers(self, paths: Sequence[Path]) -> tuple[datetime, list[_Element]]:
        moments: list[datetime] = []
        elements: dict[tuple[Any, Any], _Element] = {}
        for path, (countries, _) in zip(paths, self.parts, strict=True):
            moment, of_part = _part(path, countries, self.main_country)
            moments.append(moment)
            # An element can be in two strips. The first one counts.
            for element in of_part:
                elements.setdefault((element.raw.get("type"), element.raw.get("id")), element)
        return min(moments), list(elements.values())

    def _points(self, element: _Element, listed: set[tuple[Any, Any]]) -> list[ChargingPoint]:
        raw, tags = element.raw, element.tags
        _check_usable(tags)
        # A relation can group stations that are listed themselves, which would count them twice.
        if any((m.get("type"), m.get("ref")) in listed for m in raw.get("members") or []):
            raise _Skip("element: its members are listed themselves")
        if raw.get("type") not in ("node", "way", "relation") or not isinstance(raw.get("id"), int):
            raise _Skip("element: no ID")
        position = raw if raw["type"] == "node" else raw.get("center")
        ids = [i.strip() for i in re.split("[;,]", tags.get("ref:EU:EVSE", "")) if any(c.isalnum() for c in i)]
        try:
            first = ChargingPoint(
                source=self.source,
                country=element.country,
                time_zone=self.time_zone,
                latitude=float(position["lat"]),
                longitude=float(position["lon"]),
                point_id=f"{raw['type']}/{raw['id']}",
                site_name=_text(tags.get("name")),
                updated=_moment(raw.get("timestamp")),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise _Skip("element: unreadable position") from error
        first = replace(first, operator=_operator(tags, first))

        # A Tesla ID marks every point of the element, so that none of them stays.
        tesla_id = next((i for i in ids if is_operated_by_tesla(replace(first, operator=None, evse_id=i))), None)
        return [
            replace(first, power_kw=power, current=current, evse_id=tesla_id or (ids[n] if n < len(ids) else None))
            for n, (power, current) in enumerate(_outlets(tags, len(ids)))
        ]


def _part(path: Path, expected: Sequence[str], main_country: str) -> tuple[datetime, list[_Element]]:
    """The data time and the elements of the answer for one part, with the countries `expected`."""
    with path.open("rb") as file:
        answer = json.load(file)
    if not isinstance(answer, dict):
        raise ValueError("Not an answer of the Overpass API")
    # The server reports a query that ran out of time or memory with a remark beside a partial result.
    if "remark" in answer:
        raise ValueError(f"The query failed: {answer['remark']}")
    try:
        moment = datetime.fromisoformat(answer["osm3s"]["timestamp_osm_base"])
        entries = list(answer["elements"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("The answer has no data time or no elements") from error
    if moment.tzinfo is None:
        raise ValueError("Data time without time zone")

    elements: list[_Element] = []
    countries = iter(expected)
    country = next(countries)
    size = 0
    try:
        for entry in entries:
            if entry.get("type") != "count":
                elements.append(_Element(country or "", entry, entry.get("tags") or {}))
                size += 1
                continue
            if country is None or int(entry["tags"]["total"]) != size:
                raise ValueError("The parts of the answer do not match their counts")
            if country == main_country and not size:
                raise ValueError(f"No element in {main_country}")
            country, size = next(countries, None), 0
    except (AttributeError, KeyError, TypeError) as error:
        raise ValueError("The answer has an unreadable element") from error
    if country is not None or size:
        raise ValueError("The answer is incomplete")
    return moment, elements


def _check_usable(tags: Mapping[str, str]) -> None:
    if tags.get("access") in ("private", "no", "permit"):
        raise _Skip("element: not open to the public")
    if (
        any(tags.get(key) == "yes" for key in ("disused", "abandoned"))
        or tags.get("disused:amenity") == "charging_station"
        or tags.get("operational_status") in ("closed", "non-operational")
    ):
        raise _Skip("element: disused")
    if any(tags.get(key) not in (None, "no") for key in ("planned", "proposed", "construction")):
        raise _Skip("element: planned or under construction")

    motorcar = tags.get("motorcar")
    if motorcar in ("yes", "designated"):
        return
    if motorcar == "no" or "no" in (tags.get("motor_vehicle"), tags.get("vehicle")):
        raise _Skip("element: not for cars")
    sockets = {key.split(":")[1].lower() for key, value in tags.items() if key.startswith("socket:") and value != "no"}
    if sockets & _CAR_SOCKETS:
        return
    two_wheelers = (
        any(tags.get(key) in ("yes", "designated", "only") for key in ("bicycle", "scooter"))
        or tags.get("charging_station") in ("bicycle", "pedelec")
        or any(_EBIKE_NAME.search(tags.get(key, "")) for key in ("name", "brand", "operator"))
        or (sockets and all(s.startswith(_TWO_WHEELER_SOCKETS) for s in sockets))
    )
    if two_wheelers:
        raise _Skip("element: only for bicycles, scooters or devices")
    if "pantograph" in sockets or tags.get("bus") == "designated":
        raise _Skip("element: not for cars")


def _operator(tags: Mapping[str, str], point: ChargingPoint) -> str | None:
    """`operator`, else `network`, else `brand`: who runs the station, the network it belongs to, and
    last the brand, which is sometimes that of the hardware.

    A Tesla name in any of the three comes first, because Tesla's stations are removed by their
    operator, and some are tagged with a host as operator. A Supercharger socket without any of
    the three names means Tesla as well.
    """
    names = [
        name
        for key in ("operator", "network", "brand")
        for part in tags.get(key, "").split(";")
        if (name := _text(part)) is not None
    ]
    for name in names:
        if is_operated_by_tesla(replace(point, operator=name)):
            return name
    if names:
        return names[0]
    if any(k.startswith("socket:tesla_supercharger") and v not in ("no", "0") for k, v in tags.items()):
        return "Tesla Supercharger"
    return None


def _outlets(tags: Mapping[str, str], ids: int) -> list[tuple[float | None, Current | None]]:
    """Power and current of each point of an element, the strongest first.

    Sockets of the same current and power are taken for alternatives at the same points, so their
    number is that of the most frequent type. Different powers or currents give different points.
    `capacity` is the number of points: if the sockets give more, the strongest are taken, and if
    they give fewer, the weakest is repeated. It is ignored if it is implausible: above 50, more
    than twice what counted sockets give, or, without counted sockets, a usual power in kW.
    """
    capacity = _count(tags.get("capacity"))
    known: dict[tuple[Current, float], int] = {}
    unknown: dict[Current, int] = {}
    counted = True
    types = {key.split(":")[1] for key in tags if key.startswith("socket:")}
    for name in sorted(types):
        socket = _SOCKETS.get(name.lower())
        value = tags.get(f"socket:{name}")
        if socket is None or value in ("no", "0"):
            continue
        current, highest = socket
        count = _count(value)
        if count in _USUAL_POWERS and count != capacity:
            count = None
        counted = counted and count is not None
        for power, number in _powers(tags.get(f"socket:{name}:output"), count or 1, highest):
            if power is None:
                unknown[current] = max(unknown.get(current, 0), number)
            else:
                known[current, power] = max(known.get((current, power), 0), number)

    outlets: list[tuple[float | None, Current | None]] = []
    for current in (Current.DC, Current.AC):
        powers = sorted((p for c, p in known if c is current), reverse=True)
        of_current = [(p, current) for p in powers for _ in range(known[current, p])]
        # Sockets of unknown power add points only beyond those of known power.
        of_current += [(None, current)] * (unknown.get(current, 0) - len(of_current))
        outlets += of_current

    if capacity is not None:
        if outlets and counted:
            plausible = capacity <= 2 * len(outlets)
        else:
            plausible = capacity not in _USUAL_POWERS
        if plausible:
            last = outlets[-1] if outlets else (None, None)
            return (outlets + [last] * capacity)[:capacity]
    return outlets[:_MAX_POINTS] or [(None, None)] * min(max(ids, 1), _MAX_POINTS)


def _count(value: str | None) -> int | None:
    """None unless it is a whole number from 1 to 50."""
    text = (value or "").strip()
    number = int(text) if len(text) <= 3 and text.isascii() and text.isdigit() else 0
    return number if 1 <= number <= _MAX_POINTS else None


def _powers(text: str | None, sockets: int, highest: float) -> list[tuple[float | None, int]]:
    """The power of the sockets of one type in kW, with their number.

    Several different values are assigned only if there is one for each socket.
    """
    values = [_power(part, highest) for part in (text or "").split(";")]
    if len(set(values)) == 1:
        return [(values[0], sockets)]
    if len(values) == sockets:
        return [(value, 1) for value in values]
    return [(None, sockets)]


def _power(text: str, highest: float) -> float | None:
    """In kW. A number without a unit is in kW up to 500 and in watts from 1000. kVA count as kW."""
    match = _POWER.fullmatch(text.strip())
    if match is None:
        return None
    number = float(match[1].replace(",", "."))
    unit = (match[2] or "").lower()
    if unit == "w" or (not unit and number >= 1000):
        number /= 1000
    elif not unit and number > 500:
        return None
    return number if 1 <= number <= highest else None


def _text(value: str | None) -> str | None:
    return (value or "").strip() or None


def _moment(text: Any) -> datetime | None:
    return ocpi.changed(text, naive_is_utc=False)
