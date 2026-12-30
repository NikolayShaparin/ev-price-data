"""Places to eat, shop and more near the DC chargers of other operators than Tesla, from OpenStreetMap.

`collect` asks for the places around all positions and writes them in files by map area, as described
in docs/format.md. A run that fails writes nothing. `check` tells whether such files are complete.
"""

import argparse
import json
import logging
import re
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .amenities import (
    CATEGORIES,
    LICENCE_FIELDS,
    AmenitiesError,
    Server,
    check_drop,
    collect,
    count_places,
    one_line,
    run_logged,
)
from .dataset import content_hash, tile_at
from .dc_positions import combine, mapped_stations, mapped_stations_query, published_positions
from .sources.openstreetmap import USER_AGENT
from .tiles import timestamp, to_json

SCHEMA = 1
_ZOOM = 10
_BATCH = 100
# Without a previous index, fewer than this are taken for a broken answer or dataset.
_MINIMUM_POSITIONS = 25_000
_MINIMUM_STATIONS = 2_300
_MINIMUM_PLACES = 85_000
_COUNTS = ("sites", "places", "mappedStations")
_TILE_PATH = re.compile(rf"{_ZOOM}/[0-9]+/[0-9]+\.json")
_LOG = logging.getLogger("ev_price_data.dc_amenities")


def _now() -> datetime:
    return datetime.now(UTC)


def run(
    dataset_url: str,
    output: Path,
    previous: Path | None = None,
    accept_drop: bool = False,
    *,
    user_agent: str = USER_AGENT,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] = _now,
) -> None:
    """Collects the places and writes them to the directory `output`, which must not exist yet.

    `previous` is the directory of an earlier run. A drop of more than 30% below it, of all positions,
    of the stations in Switzerland and Liechtenstein, or of the places, is refused unless `accept_drop`
    is set. Raises AmenitiesError, DownloadError, OSError or ValueError.
    """
    started = time.monotonic()
    created = clock()
    if output.exists():
        raise AmenitiesError(f"{output} exists already")
    before = None
    if previous is not None:
        try:
            index = _read_index(previous)
            before = {name: index[name] for name in _COUNTS}
        except AmenitiesError as error:
            if not accept_drop:
                raise
            _LOG.info("%s", one_line(error))

    def verify(what: str, name: str, count: int, minimum: int = 0) -> None:
        if before is None:
            if count < minimum:
                raise AmenitiesError(f"only {count} {what}, at least {minimum} expected")
        elif not accept_drop:
            check_drop(what, count, before[name])

    with tempfile.TemporaryDirectory() as directory:
        published = published_positions(dataset_url, Path(directory))
        # Never accepted, because the files would then be about Switzerland and Liechtenstein only.
        if not published:
            raise AmenitiesError("no site with DC in the dataset")
        server = Server(Path(directory), sleep, user_agent)
        stations = mapped_stations(server.ask(mapped_stations_query()))
        positions = combine(published, stations)
        _LOG.info("%d positions, with %d stations in Switzerland and Liechtenstein", len(positions), len(stations))
        # Checked before the places are asked for, to spare the server.
        verify("stations in Switzerland and Liechtenstein", "mappedStations", len(stations), _MINIMUM_STATIONS)
        verify("positions", "sites", len(positions), _MINIMUM_POSITIONS)
        sites = collect(server, positions, _BATCH)

    per_category = count_places(sites)
    verify("places", "places", per_category.total(), _MINIMUM_PLACES)
    files = _files(sites, len(stations), created)
    _write(output, files)
    _LOG.info(
        "%d positions, %d places (%s), %d files, %d bytes, %.0f s",
        len(sites), per_category.total(), ", ".join(f"{name} {per_category[name]}" for name in CATEGORIES),
        len(files), sum(map(len, files.values())), time.monotonic() - started,
    )  # fmt: skip


def _files(sites: Sequence[Mapping[str, Any]], stations: int, created: datetime) -> dict[str, bytes]:
    """The content of each file by its path, the index last."""
    by_tile: defaultdict[tuple[int, int], list[Mapping[str, Any]]] = defaultdict(list)
    for site in sites:
        by_tile[tile_at(site["lat"], site["lon"], _ZOOM)].append(site)
    files = {
        f"{_ZOOM}/{x}/{y}.json": to_json({"schema": SCHEMA, "sites": members})
        for (x, y), members in sorted(by_tile.items())
    }
    index = {
        "schema": SCHEMA,
        "created": timestamp(created),
        **LICENCE_FIELDS,
        "sites": len(sites),
        "places": count_places(sites).total(),
        "mappedStations": stations,
        "tiles": {path: content_hash(content) for path, content in files.items()},
    }
    return files | {"index.json": to_json(index)}


def _write(output: Path, files: Mapping[str, bytes]) -> None:
    """Writes the files. The directory gets its name only when it is complete."""
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        part = Path(directory) / output.name
        for path, content in files.items():
            file = part / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
        part.rename(output)


def check(directory: Path) -> None:
    """Raises AmenitiesError unless the index is valid and each listed file is there with its hash."""
    index = _read_index(directory)
    for path, expected in index["tiles"].items():
        if not _TILE_PATH.fullmatch(path):
            raise AmenitiesError(f"{path} is not the path of a tile")
        try:
            content = (directory / path).read_bytes()
        except OSError as error:
            raise AmenitiesError(f"{path} cannot be read: {error.strerror}") from error
        if content_hash(content) != expected:
            raise AmenitiesError(f"{path} does not have the hash stated in the index")


def _read_index(directory: Path) -> dict[str, Any]:
    path = directory / "index.json"
    try:
        index = json.loads(path.read_bytes())
        if not isinstance(index, dict) or index.get("schema") != SCHEMA:
            raise ValueError(f"not an index of schema {SCHEMA}")
        if not all(type(index[name]) is int for name in _COUNTS):
            raise ValueError("unusable counts")
        if not isinstance(index["tiles"], dict) or not index["tiles"]:
            raise ValueError("no tiles")
        if not all(isinstance(index[name], str) for name in ("created", *LICENCE_FIELDS)):
            raise ValueError("unusable time, licence or credit")
        return index
    except (OSError, ValueError, KeyError) as error:
        raise AmenitiesError(f"{path} cannot be used: {type(error).__name__}: {error}") from error


def main(
    argv: Sequence[str] | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], datetime] = _now,
) -> int:
    parser = argparse.ArgumentParser(description="Places near the DC chargers of other operators than Tesla.")
    commands = parser.add_subparsers(dest="command", required=True)
    collecting = commands.add_parser("collect", help="Collect the places from OpenStreetMap.")
    collecting.add_argument("--dataset-url", required=True, help="Base URL of the published dataset.")
    collecting.add_argument("--output", type=Path, required=True, help="The directory to create.")
    collecting.add_argument("--previous", type=Path, default=None, help="The directory of the previous run.")
    collecting.add_argument("--accept-drop", action="store_true", help="Accept a drop of more than 30%%.")
    collecting.add_argument("--user-agent", default=USER_AGENT, help="The User-Agent for the OpenStreetMap server.")
    checking = commands.add_parser("check", help="Check that the files are complete.")
    checking.add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    if args.command == "check":
        try:
            check(args.directory)
        except AmenitiesError as error:
            print(one_line(error), file=sys.stderr)
            return 1
        return 0
    return run_logged(
        lambda: run(
            args.dataset_url, args.output, args.previous, args.accept_drop,
            user_agent=args.user_agent, sleep=sleep, clock=clock,
        )
    )  # fmt: skip


if __name__ == "__main__":
    sys.exit(main())
