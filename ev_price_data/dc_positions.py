"""The positions of ad-hoc chargers with DC, around which places are collected.

They come from the published tiles of the main dataset.
"""

import json
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .amenities import Position, merge
from .download import download
from .tiles import SCHEMA

# Public AC charging ends at about 44 kW, so a point of this power has DC even if its current is not stated.
_DC_FROM_KW = 50
_MERGE_M = 30
_TILES = "all/10/"
# The files are small and come from a host for static files.
_DOWNLOADS_AT_ONCE = 8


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
    base_url = base_url.rstrip("/")
    index = _read(base_url, "index.json", directory)
    paths = [path for path in index["tiles"] if path.startswith(_TILES)]
    # A tile may be newer or older than the index if the dataset is just being published.
    with ThreadPoolExecutor(_DOWNLOADS_AT_ONCE) as pool:
        tiles = list(pool.map(lambda path: _read(base_url, path, directory), paths))
    return dc_positions(site for tile in tiles for site in tile["sites"])


def dc_positions(sites: Iterable[Mapping[str, Any]]) -> list[Position]:
    """The merged positions of the published sites that have DC."""
    return _merged(Position(site["lat"], site["lon"]) for site in sites if has_dc(site))


def _merged(positions: Iterable[Position]) -> list[Position]:
    """One of each group that is closer than 30 m, sorted by latitude and longitude, whatever the order given."""
    return merge(sorted(set(positions), key=lambda p: (p.latitude, p.longitude)), _MERGE_M)


def _read(base_url: str, path: str, directory: Path) -> dict[str, Any]:
    target = directory / path
    target.parent.mkdir(parents=True, exist_ok=True)
    download(f"{base_url}/{path}", target, compressed=True)
    document = json.loads(target.read_bytes())
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        raise ValueError(f"{path}: not a file of schema {SCHEMA}")
    return document
