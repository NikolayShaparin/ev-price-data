"""The positions of ad-hoc chargers with DC, around which places are collected.

They come from the published tiles of the main dataset. For Switzerland and Liechtenstein, whose
dataset has other terms, they are those of all charging stations in OpenStreetMap instead.
"""

import json
import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .amenities import Position, merge, position_of
from .download import download
from .sources.openstreetmap import area_query
from .tiles import SCHEMA

# Public AC charging ends at about 44 kW, so a point of this power has DC even if its current is not stated.
_DC_FROM_KW = 50
_MERGE_M = 30
_TILES = "all/10/"
# The files are small and come from a host for static files.
_DOWNLOADS_AT_ONCE = 8
_MAPPED_COUNTRIES = ("CH", "LI")
_LOG = logging.getLogger("ev_price_data.dc_positions")


def has_dc(site: Mapping[str, Any]) -> bool:
    """Whether a site, as published in a tile file, has at least one power class with DC."""
    return any(is_dc(power_class) for power_class in site["classes"])


def is_dc(power_class: Mapping[str, Any]) -> bool:
    """DC of any power counts. A class whose current is not stated counts from 50 kW."""
    current = power_class.get("current")
    if current is None:
        return power_class.get("kw", 0) >= _DC_FROM_KW
    return current == "DC"


def published_positions(base_url: str, directory: Path) -> list[Position]:
    """The merged positions of the sites with DC in the main dataset below `base_url`.

    The dataset in `sfoe/` has an index of its own and is not read. `directory` takes the downloaded
    files. Raises DownloadError or ValueError if a file cannot be had or used.
    """
    started = time.monotonic()
    base_url = base_url.rstrip("/")
    index = _read(base_url, "index.json", directory)
    paths = [path for path in index["tiles"] if path.startswith(_TILES)]
    # A tile may be newer or older than the index if the dataset is just being published.
    with ThreadPoolExecutor(_DOWNLOADS_AT_ONCE) as pool:
        tiles = list(pool.map(lambda path: _read(base_url, path, directory), paths))
    sites = [site for tile in tiles for site in tile["sites"]]
    positions = dc_positions(sites)
    _LOG.info(
        "%d tiles of %s with %d sites read, %d positions with DC, %.0f s",
        len(tiles), index["created"], len(sites), len(positions), time.monotonic() - started,
    )  # fmt: skip
    return positions


def dc_positions(sites: Iterable[Mapping[str, Any]]) -> list[Position]:
    """The merged positions of the published sites that have DC."""
    return _merged(Position(site["lat"], site["lon"]) for site in sites if has_dc(site))


def mapped_stations_query() -> str:
    """The query for all charging stations in Switzerland and Liechtenstein."""
    return area_query(_MAPPED_COUNTRIES)


def mapped_stations(elements: Sequence[Mapping[str, Any]]) -> list[Position]:
    """The merged positions of the stations in the answer to that query.

    Stations with only AC are included: a position that no charger matches does no harm. Raises
    ValueError if a country has no station, for example because its outline is broken at the moment.
    """
    totals = [int(element["tags"]["total"]) for element in elements if element.get("type") == "count"]
    if len(totals) != len(_MAPPED_COUNTRIES) or 0 in totals:
        raise ValueError(f"Stations in {', '.join(_MAPPED_COUNTRIES)}: {totals}")
    positions = (position_of(element) for element in elements)
    return _merged(Position(round(p.latitude, 5), round(p.longitude, 5)) for p in positions if p is not None)


def combine(published: Iterable[Position], stations: Iterable[Position]) -> list[Position]:
    """All positions, sorted. At the border, a station closer than 30 m to a published position is left out."""
    return sorted(merge([*published, *stations], _MERGE_M), key=lambda p: (p.latitude, p.longitude))


def _merged(positions: Iterable[Position]) -> list[Position]:
    """One of each group that is closer than 30 m, sorted by latitude and longitude, whatever the order given."""
    return merge(sorted(set(positions), key=lambda p: (p.latitude, p.longitude)), _MERGE_M)


def _read(base_url: str, path: str, directory: Path) -> dict[str, Any]:
    target = directory / path
    target.parent.mkdir(parents=True, exist_ok=True)
    download(f"{base_url}/{path}", target, compressed=True, log_level=logging.DEBUG)
    document = json.loads(target.read_bytes())
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        raise ValueError(f"{path}: not a file of schema {SCHEMA}")
    return document
