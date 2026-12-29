"""Places to eat, shop and more within walking distance of Tesla Superchargers, from OpenStreetMap.

First one query for the positions of the chargers, then one after another for the places around
a few of them at a time. All goes into one file. A run that fails writes nothing.
"""

import argparse
import gzip
import json
import logging
import math
import os
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from .download import LONGEST_PAUSE_SECONDS, DownloadError, download
from .sources.openstreetmap import USER_AGENT

SERVER_URL = "https://overpass-api.de/api/interpreter"
SCHEMA = 1
# In the order in which the places of a site are listed.
CATEGORIES = ("food", "supermarket", "shop", "toilets", "fuel")
RADIUS_M = 200
# A little more than RADIUS_M, because the server can measure distances in another way.
_QUERY_RADIUS_M = 210
_MERGE_M = 100
_PER_CATEGORY = 3
_BATCH = 25
_REQUEST_PAUSE = 15
_ATTEMPTS = 5
# Doubled after each further failure.
_RETRY_PAUSE = 30
# Without a previous file, fewer positions than this are taken for a broken answer.
_MINIMUM_POSITIONS = 1500
# South, west, north, east: Europe, and the Canary Islands with Madeira.
_BOXES = ("34,-25,72,45", "27,-19,34,-13")
_NAME_KEYS = ("brand", "operator", "network", "name")
_HEAD = "[out:json][timeout:150];"
_OUTPUT = "out tags center;"
_PLACE_FILTERS = (
    '["amenity"~"^(restaurant|fast_food|cafe|toilets|fuel)$"]',
    '["shop"~"^(supermarket|bakery|convenience|kiosk)$"]',
    '["toilets"="yes"]',
)
_EARTH_RADIUS_M = 6_371_009
# The fields about the licence in the published files.
LICENCE_FIELDS = {
    "licence": "ODbL-1.0",
    "licenceUrl": "https://opendatacommons.org/licenses/odbl/1-0/",
    "attribution": "© OpenStreetMap contributors",
}
_LOG = logging.getLogger("ev_price_data.amenities")

type _Vector = tuple[float, float, float]
type _Cell = tuple[int, int, int]


class AmenitiesError(Exception):
    """The file is not written, for the reason given."""


@dataclass(frozen=True)
class Position:
    """Latitude and longitude in degrees. Those of chargers are rounded as they are published."""

    latitude: float
    longitude: float


def positions_query() -> str:
    """The query for all charging stations that name Tesla."""
    statements = "".join(
        f'nwr["amenity"="charging_station"]["{key}"~"tesla",i]({box});' for box in _BOXES for key in _NAME_KEYS
    )
    return f"{_HEAD}({statements});{_OUTPUT}"


def places_query(positions: Sequence[Position]) -> str:
    """The query for the places around the positions.

    One statement for each position and filter, because `around` with several coordinates means
    the surroundings of a line through them.
    """
    statements = "".join(
        f"nwr{selector}(around:{_QUERY_RADIUS_M},{p.latitude:.5f},{p.longitude:.5f});"
        for p in positions
        for selector in _PLACE_FILTERS
    )
    return f"{_HEAD}({statements});{_OUTPUT}"


def find_positions(elements: Iterable[Mapping[str, Any]]) -> list[Position]:
    """The positions of the Superchargers among the elements, sorted by latitude and longitude.

    Destination chargers are left out. Of positions closer than 100 m to one another one is kept,
    preferably that of an element that is called a Supercharger.
    """
    candidates: list[tuple[bool, str, int, Position]] = []
    for element in elements:
        tags = _tags(element)
        text = " ".join(str(tags.get(key, "")) for key in _NAME_KEYS).casefold()
        named = "supercharger" in text
        position = position_of(element)
        if position is not None and (named or "destination" not in text):
            published = Position(round(position.latitude, 5), round(position.longitude, 5))
            candidates.append((not named, *_identity(element), published))

    kept = merge((position for *_, position in sorted(candidates, key=lambda c: c[:3])), _MERGE_M)
    return sorted(kept, key=lambda p: (p.latitude, p.longitude))


def merge(positions: Iterable[Position], metres: float) -> list[Position]:
    """Of positions closer than `metres` to one another, the one that comes first."""
    # The kept positions by cell of a grid as wide as the distance, so that every one that is
    # closer is in the same cell or in one next to it.
    near: defaultdict[_Cell, list[_Vector]] = defaultdict(list)
    kept: list[Position] = []
    for position in positions:
        vector = _vector(position.latitude, position.longitude)
        x, y, z = (math.floor(value / metres) for value in vector)
        if any(
            math.dist(vector, other) < metres
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
            for dz in (-1, 0, 1)
            for other in near.get((x + dx, y + dy, z + dz), ())
        ):
            continue
        near[x, y, z].append(vector)
        kept.append(position)
    return kept


def places_around(positions: Sequence[Position], elements: Iterable[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    """For each position the places within 200 m of it, at most three of each category, the nearest first."""
    vectors = [_vector(p.latitude, p.longitude) for p in positions]
    # For each position and category the distance, identity and fields of each place.
    found: list[defaultdict[str, list[tuple[float, tuple[str, int], dict[str, str]]]]] = [
        defaultdict(list) for _ in positions
    ]
    for element in elements:
        position = position_of(element)
        categories = _categories(_tags(element))
        if position is None or not categories:
            continue
        vector = _vector(position.latitude, position.longitude)
        for at, centre in enumerate(vectors):
            distance = math.dist(centre, vector)
            if distance <= RADIUS_M:
                for category, fields in categories.items():
                    found[at][category].append((distance, _identity(element), fields))

    result = []
    for of_position in found:
        places = []
        for category in CATEGORIES:
            for distance, _, fields in sorted(of_position.get(category, []), key=lambda p: p[:2])[:_PER_CATEGORY]:
                place: dict[str, Any] = {"category": category}
                if "name" in fields:
                    place["name"] = fields["name"]
                place["distance"] = round(distance)
                places.append(place | {key: value for key, value in fields.items() if key != "name"})
        result.append(places)
    return result


def _categories(tags: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """The categories of an element, each with the name, hours and access that it has there."""
    amenity, shop = tags.get("amenity"), tags.get("shop")
    access = tags.get("access")
    toilets_access = access if amenity == "toilets" else tags.get("toilets:access", access)
    matches = {
        "food": amenity in ("restaurant", "fast_food", "cafe"),
        "supermarket": shop == "supermarket",
        "shop": shop in ("bakery", "convenience", "kiosk"),
        "toilets": (amenity == "toilets" or tags.get("toilets") == "yes") and toilets_access not in ("private", "no"),
        "fuel": amenity == "fuel",
    }
    result = {}
    for category in (c for c in CATEGORIES if matches[c]):
        fields = {}
        for field, key in (("name", "name"), ("hours", "opening_hours")):
            value = tags.get(key)
            if isinstance(value, str) and value.strip():
                fields[field] = value.strip()
        if (toilets_access if category == "toilets" else access) == "customers":
            fields["access"] = "customers"
        result[category] = fields
    return result


def _tags(element: Mapping[str, Any]) -> Mapping[str, Any]:
    tags = element.get("tags")
    return tags if isinstance(tags, dict) else {}


def _identity(element: Mapping[str, Any]) -> tuple[str, int]:
    number = element.get("id")
    return str(element.get("type")), number if isinstance(number, int) else 0


def position_of(element: Mapping[str, Any]) -> Position | None:
    """That of a node, or the centre of a way or relation. None if unusable."""
    holder = element if element.get("type") == "node" else element.get("center")
    if not isinstance(holder, dict):
        return None
    latitude, longitude = holder.get("lat"), holder.get("lon")
    if not (isinstance(latitude, int | float) and isinstance(longitude, int | float)):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    return Position(float(latitude), float(longitude))


def _vector(latitude: float, longitude: float) -> _Vector:
    """The position in metres from the centre of the earth. Over 200 m, the straight line is as long as the arc."""
    latitude, longitude = math.radians(latitude), math.radians(longitude)
    from_axis = _EARTH_RADIUS_M * math.cos(latitude)
    return from_axis * math.cos(longitude), from_axis * math.sin(longitude), _EARTH_RADIUS_M * math.sin(latitude)


class Server:
    """Asks the Overpass server, one request at a time, with pauses."""

    def __init__(self, directory: Path, sleep: Callable[[float], None], user_agent: str = USER_AGENT) -> None:
        self._target = directory / "answer.json"
        self._sleep = sleep
        self._user_agent = user_agent
        self._asked = False

    def ask(self, query: str) -> list[dict[str, Any]]:
        """The elements of the answer to the query. Raises DownloadError if it cannot be had."""
        if self._asked:
            self._sleep(_REQUEST_PAUSE)
        self._asked = True
        form = urlencode({"data": query}).encode("ascii")
        for attempt in range(1, _ATTEMPTS + 1):
            requested = None
            try:
                download(SERVER_URL, self._target, data=form, user_agent=self._user_agent, attempts=1, sleep=self._sleep)
                return _elements(self._target)
            except DownloadError as error:
                if error.status is not None and error.status != 429 and error.status < 500:
                    raise
                problem: Exception = error
                requested = error.requested_pause
            except ValueError as error:
                problem = error
            if requested is not None and requested > LONGEST_PAUSE_SECONDS:
                raise DownloadError(f"{SERVER_URL}: it asked for a pause of {requested:.0f} s")
            if attempt == _ATTEMPTS:
                break
            pause = max(_RETRY_PAUSE * 2 ** (attempt - 1), requested or 0)
            _LOG.info("attempt %d of %d failed, retry in %.0f s: %s", attempt, _ATTEMPTS, pause, one_line(problem))
            self._sleep(pause)
        raise DownloadError(f"{SERVER_URL}: given up after {_ATTEMPTS} attempts: {problem}") from problem


def collect(server: Server, positions: Sequence[Position], batch_size: int) -> list[dict[str, Any]]:
    """The published site with its places for each position, with one request per batch. Raises DownloadError."""
    sites: list[dict[str, Any]] = []
    batches = math.ceil(len(positions) / batch_size)
    for number in range(1, batches + 1):
        batch = positions[(number - 1) * batch_size : number * batch_size]
        started = time.monotonic()
        found = places_around(batch, server.ask(places_query(batch)))
        sites += [{"lat": p.latitude, "lon": p.longitude, "places": places} for p, places in zip(batch, found)]
        count = sum(map(len, found))
        _LOG.info("batch %d of %d, %d places, %.1f s", number, batches, count, time.monotonic() - started)
    return sites


def count_places(sites: Iterable[Mapping[str, Any]]) -> Counter[str]:
    """The number of places of each category."""
    return Counter(place["category"] for site in sites for place in site["places"])


def _elements(path: Path) -> list[dict[str, Any]]:
    """The elements of an answer. Raises ValueError if it is not a complete answer of the Overpass API."""
    with path.open("rb") as file:
        answer = json.load(file)
    if not isinstance(answer, dict):
        raise ValueError("Not an answer of the Overpass API")
    # The server reports a query that ran out of time or memory with a remark beside a partial result.
    if "remark" in answer:
        raise ValueError(f"The query failed: {answer['remark']}")
    elements = answer.get("elements")
    if "osm3s" not in answer or not isinstance(elements, list) or not all(isinstance(e, dict) for e in elements):
        raise ValueError("Not an answer of the Overpass API")
    return elements


def one_line(problem: object) -> str:
    return " ".join(str(problem).split())


def _previous_counts(path: Path) -> tuple[int, int]:
    """The number of positions and of places in an earlier file."""
    try:
        content = json.loads(path.read_bytes())
        if not isinstance(content, dict) or content.get("schema") != SCHEMA:
            raise ValueError(f"not a file of schema {SCHEMA}")
        sites = content["sites"]
        if not isinstance(sites, list) or not all(isinstance(site["places"], list) for site in sites):
            raise ValueError("sites or places are not lists")
        return len(sites), sum(len(site["places"]) for site in sites)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise AmenitiesError(f"the previous file {path} cannot be used: {error}") from error


def check_drop(what: str, count: int, before: int) -> None:
    """Refuses a number that is more than 30% below the one before."""
    if count * 10 < before * 7:
        raise AmenitiesError(f"only {count} {what}, {before} before, a drop of more than 30%")


def _now() -> datetime:
    return datetime.now(UTC)


def run(
    output: Path,
    previous: Path | None = None,
    accept_drop: bool = False,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] = _now,
) -> None:
    """Collects the places and writes them to `output`, which is changed only if all succeeds.

    A drop of more than 30% below `previous` is refused unless `accept_drop` is set. Without
    a previous file there must be 1,500 positions. Raises AmenitiesError, DownloadError or OSError.
    """
    started = time.monotonic()
    created = clock().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    before = None
    if previous is not None:
        try:
            before = _previous_counts(previous)
        except AmenitiesError as error:
            if not accept_drop:
                raise
            _LOG.info("%s", one_line(error))

    with tempfile.TemporaryDirectory() as directory:
        server = Server(Path(directory), sleep)
        positions = find_positions(server.ask(positions_query()))
        # Checked before the places are asked for, to spare the server.
        if before is None:
            if len(positions) < _MINIMUM_POSITIONS:
                raise AmenitiesError(f"only {len(positions)} positions, at least {_MINIMUM_POSITIONS} expected")
        elif not positions:
            raise AmenitiesError("no positions")
        elif not accept_drop:
            check_drop("positions", len(positions), before[0])

        sites = collect(server, positions, _BATCH)

    per_category = count_places(sites)
    total = per_category.total()
    if before is not None and not accept_drop:
        check_drop("places", total, before[1])

    content = {
        "schema": SCHEMA,
        "created": created,
        **LICENCE_FIELDS,
        "sites": sites,
    }
    data = (json.dumps(content, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    output.parent.mkdir(parents=True, exist_ok=True)
    part = output.with_name(output.name + ".part")
    try:
        part.write_bytes(data)
        part.replace(output)
    finally:
        part.unlink(missing_ok=True)
    _LOG.info(
        "%d positions, %d places (%s), %d bytes, %d bytes with gzip, %.0f s",
        len(positions), total, ", ".join(f"{name} {per_category[name]}" for name in CATEGORIES),
        len(data), len(gzip.compress(data)), time.monotonic() - started,
    )  # fmt: skip


def main(
    argv: Sequence[str] | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] = _now,
) -> int:
    parser = argparse.ArgumentParser(description="Collect the places near Tesla Superchargers from OpenStreetMap.")
    parser.add_argument("--output", type=Path, required=True, help="The file to write.")
    parser.add_argument("--previous", type=Path, default=None, help="The file of the previous run.")
    parser.add_argument("--accept-drop", action="store_true", help="Accept a drop of more than 30%%.")
    args = parser.parse_args(argv)
    return run_logged(lambda: run(args.output, args.previous, args.accept_drop, sleep=sleep, clock=clock))


def run_logged(action: Callable[[], None]) -> int:
    """Runs the action with its log on the standard error. Returns the exit code, 1 with a message if it fails."""
    package_log = logging.getLogger("ev_price_data")
    level = package_log.level
    handler = logging.StreamHandler()
    package_log.setLevel(logging.INFO)
    package_log.addHandler(handler)
    try:
        action()
    except (AmenitiesError, DownloadError, OSError, ValueError) as error:
        message = f"Nothing written: {one_line(error)}"
        print(message, file=sys.stderr)
        if os.environ.get("GITHUB_ACTIONS"):
            # Shown with the run.
            print(f"::error::{message.replace('%', '%25')}")
        return 1
    finally:
        package_log.removeHandler(handler)
        package_log.setLevel(level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
