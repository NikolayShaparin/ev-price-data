"""Writes the published files: the tiles of both layers and `index.json`, as described in docs/format.md."""

import hashlib
import math
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .model import Site
from .tiles import SCHEMA, Record, tile_document, timestamp, to_json, without_none

CHANGES = (
    "Converted to another format and combined with other sources. Prices were converted to include VAT;"
    " unclear prices, duplicates and Tesla sites were left out."
)


@dataclass(frozen=True)
class Licence:
    name: str
    """SPDX identifier, or the name if there is none."""
    url: str | None = None


ODBL = Licence("ODbL-1.0", "https://opendatacommons.org/licenses/odbl/1-0/")


@dataclass(frozen=True)
class SourceInfo:
    """What must be stated about a source whose data is published."""

    name: str
    credit: str
    licence: Licence
    updated: datetime
    """The moment to which the data of the source refers."""
    changes: str = CHANGES
    """The note that the data was changed, which licences such as CC BY require."""
    url: str | None = None
    """Page of the source or its dataset, an `https` address."""

    def __post_init__(self) -> None:
        if self.updated.tzinfo is None:
            raise ValueError(f"Time without time zone: {self.updated}")


@dataclass(frozen=True)
class _Layer:
    name: str
    zoom: int
    contains: Callable[[Site], bool]


_ALL = _Layer("all", 10, lambda site: True)
_FAST = _Layer("fast", 6, lambda site: site.has_priced_fast_class)


def tile_at(latitude: float, longitude: float, zoom: int) -> tuple[int, int]:
    """Column and row of the Web Mercator tile. Positions beyond the edge of the map are in the outermost tile."""
    count = 1 << zoom
    x = math.floor(count * (math.radians(longitude) / math.pi + 1) / 2)
    y = math.floor(count * (1 - math.asinh(math.tan(math.radians(latitude))) / math.pi) / 2)
    return min(max(x, 0), count - 1), min(max(y, 0), count - 1)


def write_dataset(
    directory: Path,
    sites: Iterable[Site],
    sources: Mapping[str, SourceInfo],
    created: datetime,
    licence: Licence = ODBL,
) -> None:
    """Writes the dataset into a directory that is empty or does not exist yet.

    `sources` describes at least every source key that occurs in the sites. The files depend only
    on the arguments, and not on the order of the sites. `index.json` is written last, so without
    it a dataset is incomplete.
    """
    if created.tzinfo is None:
        raise ValueError(f"Time without time zone: {created}")
    ordered = sorted(sites, key=lambda s: (s.latitude, s.longitude, (s.operator or "").casefold()))
    source_records = _sources(ordered, sources)
    files = {
        path: to_json(tile_document(members)) for layer in (_ALL, _FAST) for path, members in _tiles(layer, ordered)
    }
    index = without_none(
        schema=SCHEMA,
        created=timestamp(created),
        licence=licence.name,
        licenceUrl=licence.url,
        sites=len(ordered),
        tiles={path: content_hash(files[path]) for path in sorted(files)},
        sources=source_records,
    )

    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise FileExistsError(f"Not empty: {directory}")
    for path, content in [*files.items(), ("index.json", to_json(index))]:
        file = directory / path
        file.parent.mkdir(parents=True, exist_ok=True)
        # Never replaces a file that something else has created in the meantime.
        with file.open("xb") as output:
            output.write(content)


def content_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:16]


def _tiles(layer: _Layer, sites: Iterable[Site]) -> Iterable[tuple[str, list[Site]]]:
    by_tile: dict[tuple[int, int], list[Site]] = defaultdict(list)
    for site in sites:
        if layer.contains(site):
            by_tile[tile_at(site.latitude, site.longitude, layer.zoom)].append(site)
    return ((f"{layer.name}/{layer.zoom}/{x}/{y}.json", members) for (x, y), members in by_tile.items())


def _sources(sites: Iterable[Site], sources: Mapping[str, SourceInfo]) -> Record:
    """The description of each source that occurs in the sites."""
    points: Counter[str] = Counter()
    priced: Counter[str] = Counter()
    for site in sites:
        for power_class in site.classes:
            points[power_class.source_key] += power_class.points
            if power_class.tariff is not None:
                priced[power_class.source_key] += power_class.points
    missing = points.keys() - sources.keys()
    if missing:
        raise ValueError(f"Sources without a description: {sorted(missing)}")
    return {
        key: without_none(
            name=sources[key].name,
            credit=sources[key].credit,
            licence=sources[key].licence.name,
            licenceUrl=sources[key].licence.url,
            changes=sources[key].changes,
            url=sources[key].url,
            updated=timestamp(sources[key].updated),
            points=points[key],
            pricedPoints=priced[key],
        )
        for key in sorted(points)
    }
