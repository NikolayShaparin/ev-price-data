"""The last check of a written dataset before it is published."""

import gzip
import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .dataset import content_hash, tile_at
from .model import FAST_FROM_KW, MINUTES_PER_DAY, Approximate, ChargingPoint, ComponentKind, Current
from .tesla import is_operated_by_tesla
from .tiles import SCHEMA

MAX_TILE_BYTES = 300_000
"""Compressed with gzip. A larger tile is only a warning."""
# In percent.
_MAX_DROP = 30
_TILE_PATH = re.compile(r"(all/10|fast/6)/(\d{1,4})/(\d{1,4})\.json")


@dataclass(frozen=True)
class PriceLimits:
    """The plausible range, in euros. Both ends belong to it."""

    lowest: Decimal
    """Per kWh."""
    highest: Decimal
    highest_fees: Mapping[ComponentKind, Decimal]
    """For every kind of fee."""
    units_per_euro: Mapping[str, Decimal]
    """Exchange rates. A price in a currency without rate cannot be checked, which is a problem."""


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    """If there is any, the dataset must not be published."""
    warnings: list[str] = field(default_factory=list)


def check_dataset(
    directory: Path,
    limits: PriceLimits,
    previous_index: Mapping[str, Any] | None = None,
    *,
    accepted_loss: int = 0,
    other_files: Collection[str] = (),
    require_price: bool = True,
) -> Report:
    """All problems of the dataset in the directory.

    `previous_index` is the `index.json` of the published dataset, None for the first publication.
    `accepted_loss` is the number of sites by which sources are lower because a lower result of
    theirs has just been accepted; they do not count as a loss of the dataset. `other_files` are
    the paths, with `/`, of files that are published although `index.json` does not list them.
    Without `require_price` a dataset in which no site has a price is accepted, as it is when the
    prices of its sources have expired.
    """
    check = _Check(limits)
    index = check.index(directory)
    if index is None:
        return check.report
    listed = index.get("tiles")
    listed = listed if isinstance(listed, dict) else {}
    for path in sorted(listed):
        check.tile(directory, path, listed[path])

    expected = {"index.json", *listed, *other_files}
    for file in sorted(directory.rglob("*")):
        path = file.relative_to(directory).as_posix()
        if not file.is_dir() and path not in expected:
            check.error(path, "not listed in index.json")

    check.totals(index, previous_index, accepted_loss, require_price)
    return check.report


# What a field of a record must contain. A predicate returns whether a value is acceptable.
type _Predicate = Callable[[Any], bool]


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def _is_integer(low: int, high: int | None = None) -> _Predicate:
    return lambda value: type(value) is int and value >= low and (high is None or value <= high)


def _is_number(value: Any) -> bool:
    return type(value) in (int, float)


def _is_moment(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _is_zone(value: Any) -> bool:
    if not _is_text(value):
        return False
    try:
        ZoneInfo(value)
    except (KeyError, ValueError, OSError):
        return False
    return True


def _matches(pattern: str) -> _Predicate:
    return lambda value: isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _is_list(minimum: int = 0) -> _Predicate:
    return lambda value: isinstance(value, list) and len(value) >= minimum


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


# Required fields, then optional ones.
type _Fields = tuple[dict[str, _Predicate], dict[str, _Predicate]]

_INDEX: _Fields = (
    {
        "schema": lambda v: type(v) is int and v == SCHEMA,
        "created": _is_moment,
        "licence": _is_text,
        "sites": _is_integer(0),
        "tiles": _is_object,
        "sources": _is_object,
    },
    {"licenceUrl": _is_text},
)
_SOURCE: _Fields = (
    {
        "name": _is_text,
        "credit": _is_text,
        "licence": _is_text,
        "changes": _is_text,
        "updated": _is_moment,
        "points": _is_integer(0),
        "pricedPoints": _is_integer(0),
    },
    {"licenceUrl": _is_text, "url": _matches(r"https://[^\s/?#]+\S*")},
)
_TILE: _Fields = (
    {
        "schema": lambda v: type(v) is int and v == SCHEMA,
        "timeZone": _is_zone,
        "tariffs": _is_list(),
        "sites": _is_list(1),
    },
    {},
)
_SITE: _Fields = (
    {
        "lat": lambda v: _is_number(v) and -90 <= v <= 90,
        "lon": lambda v: _is_number(v) and -180 <= v <= 180,
        "country": _matches("[A-Z]{2}"),
        "classes": _is_list(1),
    },
    {"timeZone": _is_zone, "operator": _is_text, "name": _is_text},
)
_CLASS: _Fields = (
    {"points": _is_integer(1), "source": _is_text},
    {
        "kw": lambda v: _is_number(v) and 0 < v < float("inf"),
        "current": lambda v: isinstance(v, str) and v in tuple(Current),
        "tariff": _is_integer(0),
        "updated": _is_moment,
        "ids": lambda v: isinstance(v, list) and len(v) > 0 and all(isinstance(i, str) for i in v),
    },
)
_TARIFF: _Fields = (
    {"currency": _matches("[A-Z]{3}"), "prices": _is_list(1)},
    {"fees": _is_list(1), "approximate": lambda v: isinstance(v, str) and v in tuple(Approximate)},
)
_WINDOW: dict[str, _Predicate] = {
    "days": _is_integer(1, 127),
    "start": _is_integer(0, MINUTES_PER_DAY - 1),
    "end": _is_integer(1, MINUTES_PER_DAY),
    "validFrom": _is_moment,
    "validUntil": _is_moment,
}
_PRICE: _Fields = ({"price": _is_integer(1)}, _WINDOW)
_FEE: _Fields = (
    {"kind": lambda v: isinstance(v, str) and v != "energy" and v in tuple(ComponentKind), "price": _is_integer(0)},
    {"after": _is_integer(1), "step": _is_integer(2), **_WINDOW},
)


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


class _Check:
    def __init__(self, limits: PriceLimits) -> None:
        self.limits = limits
        self.report = Report()
        # What the tiles contain. A site is identified by position and operator.
        self.sites: dict[str, Counter[tuple[float, float, str]]] = {"all": Counter(), "fast": Counter()}
        self.priced_fast: Counter[tuple[float, float, str]] = Counter()
        self.points: Counter[str] = Counter()
        self.priced: Counter[str] = Counter()

    def error(self, where: str, problem: str) -> None:
        self.report.errors.append(f"{where}: {problem}")

    def parse(self, where: str, content: bytes) -> Any:
        try:
            return json.loads(content.decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError) as error:
            self.error(where, f"not valid JSON: {error}")
            return None

    def record(self, where: str, value: Any, expected: _Fields) -> dict[str, Any]:
        """The usable fields of the record. Every missing, unknown or unusable field is a problem."""
        if not isinstance(value, dict):
            self.error(where, "not an object")
            return {}
        required, optional = expected
        for name in required.keys() - value.keys():
            self.error(where, f"{name} is missing")
        usable = {}
        for name, content in value.items():
            accepts = required.get(name) or optional.get(name)
            if accepts is None:
                self.error(where, f"unknown field {name}")
            elif accepts(content):
                usable[name] = content
            else:
                self.error(where, f"unusable {name}: {content!r:.60}")
        return usable

    def index(self, directory: Path) -> dict[str, Any] | None:
        try:
            content = (directory / "index.json").read_bytes()
        except OSError as error:
            self.error("index.json", f"cannot be read: {error.strerror}")
            return None
        document = self.parse("index.json", content)
        if document is None:
            return None
        index = self.record("index.json", document, _INDEX)
        if "sources" in index:
            index["sources"] = {
                key: self.record(f"index.json, source {key}", source, _SOURCE)
                for key, source in index["sources"].items()
            }
        return index

    def tile(self, directory: Path, path: str, expected_hash: Any) -> None:
        match = _TILE_PATH.fullmatch(path)
        if match is None:
            self.error(path, "listed in index.json, but not the path of a tile")
            return
        try:
            content = (directory / path).read_bytes()
        except OSError as error:
            self.error(path, f"listed in index.json, but cannot be read: {error.strerror}")
            return
        if content_hash(content) != expected_hash:
            self.error(path, "content does not have the hash stated in index.json")
        size = len(gzip.compress(content, mtime=0))
        if size >= MAX_TILE_BYTES:
            self.report.warnings.append(f"{path}: {size} bytes compressed, the limit is {MAX_TILE_BYTES}")
        document = self.parse(path, content)
        if document is None:
            return
        tile = self.record(path, document, _TILE)
        tariffs = tile.get("tariffs", [])
        for number, tariff in enumerate(tariffs):
            self.tariff(f"{path}, tariff {number}", tariff)
        layer, zoom = match[1].split("/")
        for number, site in enumerate(tile.get("sites", [])):
            self.site(f"{path}, site {number}", site, layer, (int(zoom), int(match[2]), int(match[3])), len(tariffs))

    def tariff(self, where: str, value: Any) -> None:
        tariff = self.record(where, value, _TARIFF)
        currency = tariff.get("currency")
        rate = Decimal(1) if currency == "EUR" else self.limits.units_per_euro.get(currency)
        if currency is not None and rate is None:
            self.error(where, f"no exchange rate for {currency}, so its prices cannot be checked")
        entries = [("price", p) for p in tariff.get("prices", [])] + [("fee", f) for f in tariff.get("fees", [])]
        for name, entry in entries:
            fields = self.record(f"{where}, {name}", entry, _PRICE if name == "price" else _FEE)
            if fields.get("start", 0) >= fields.get("end", MINUTES_PER_DAY):
                self.error(f"{where}, {name}", "end is not after start")
            if rate is None or "price" not in fields:
                continue
            if name == "price":
                low, high = self.limits.lowest, self.limits.highest
            elif "kind" in fields:
                low, high = Decimal(0), self.limits.highest_fees[ComponentKind(fields["kind"])]
            else:
                continue
            amount = Decimal(fields["price"]) / 1_000_000
            if not low <= amount / rate <= high:
                self.error(f"{where}, {name}", f"{amount} {currency} is outside of the plausible range")

    def site(self, where: str, value: Any, layer: str, tile: tuple[int, int, int], tariffs: int) -> None:
        site = self.record(where, value, _SITE)
        operator = site.get("operator", "")
        classes = [self.record(f"{where}, class {n}", c, _CLASS) for n, c in enumerate(site.get("classes", []))]
        for power_class in classes:
            if power_class.get("tariff", -1) >= tariffs:
                self.error(where, f"there is no tariff {power_class['tariff']}")
        # The operator can be a party code, and the source can be Tesla itself.
        for key in {c.get("source", "") for c in classes} or {""}:
            source, _, part = key.partition("/")
            point = ChargingPoint(
                source=source,
                sub_source=part or None,
                country="ZZ",
                time_zone="UTC",
                latitude=0,
                longitude=0,
                operator=operator,
                party=operator,
            )
            if is_operated_by_tesla(point):
                self.error(where, f"operated by Tesla: {operator or key}")
                break
        is_priced_fast = any("tariff" in c and c.get("kw", 0) >= FAST_FROM_KW for c in classes)
        if layer == "fast" and not is_priced_fast:
            self.error(where, "has no priced fast class, so it does not belong in a fast tile")
        if layer == "all":
            for power_class in classes:
                key, count = power_class.get("source"), power_class.get("points", 0)
                if key is not None:
                    self.points[key] += count
                    self.priced[key] += count if "tariff" in power_class else 0
        if "lat" not in site or "lon" not in site:
            return
        zoom, x, y = tile
        if tile_at(site["lat"], site["lon"], zoom) != (x, y):
            self.error(where, f"position {site['lat']}, {site['lon']} is not in this tile")
        identity = site["lat"], site["lon"], operator.casefold()
        self.sites[layer][identity] += 1
        if layer == "all" and is_priced_fast:
            self.priced_fast[identity] += 1

    def totals(
        self,
        index: Mapping[str, Any],
        previous: Mapping[str, Any] | None,
        accepted_loss: int,
        require_price: bool,
    ) -> None:
        total = self.sites["all"].total()
        if total == 0:
            self.error("dataset", "contains no site")
        if "sites" in index and index["sites"] != total:
            self.error("index.json", f"states {index['sites']} sites, the tiles contain {total}")
        for layer, sites in self.sites.items():
            twice = sum(count - 1 for count in sites.values())
            if twice:
                self.error("dataset", f"{twice} sites occur twice in the {layer} tiles")
        for message, difference in (
            ("priced fast sites are missing in the fast tiles", self.priced_fast - self.sites["fast"]),
            ("sites in the fast tiles are not priced fast sites of the all tiles", self.sites["fast"] - self.priced_fast),
        ):
            if difference:
                self.error("dataset", f"{difference.total()} {message}")

        sources = index.get("sources", {})
        for key in sorted(self.points.keys() - sources.keys()):
            self.error("index.json", f"source {key} is not described")
        for key, source in sources.items():
            for name, counted in (("points", self.points[key]), ("pricedPoints", self.priced[key])):
                if name in source and source[name] != counted:
                    self.error("index.json", f"source {key} states {source[name]} {name}, the tiles contain {counted}")
        if require_price and not self.priced.total():
            self.error("dataset", "contains no site with a price")

        if previous is None:
            return
        before = previous.get("sites")
        if type(before) is not int:
            self.report.warnings.append("previous index.json: states no number of sites, so the loss is not checked")
        elif total * 100 < (before - accepted_loss) * (100 - _MAX_DROP):
            accepted = f", {accepted_loss} of the loss accepted" if accepted_loss else ""
            self.error("dataset", f"{total} sites are more than 30% fewer than the {before} before{accepted}")
