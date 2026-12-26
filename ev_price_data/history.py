"""The last good result of each source, and whether to use it in place of a new one.

Each source is decided on its own, so a failing source cannot affect another one. Its history is
one compressed JSON file, which is published with the dataset and downloaded again by the next run.
A source can consist of parts that are read separately. Then each part is decided like a source.

A new result is rejected if it is empty, or if its number of sites or of priced points is more
than 30% below that of the last good result, which is then used with its own data time. 14 days
after its successful run, its prices are no longer used. From then on a lower result is accepted
if it is stable: over at least 7 days and 5 successful runs, every rejected result differed by at
most 10% in both numbers from the first of them. A result that differs more starts a new series,
and so does an empty one. A failed run neither counts nor ends a series.

A part of a source can be so small that a few chargers are more than 30% of it. So a part may lose up to
`SMALL_LOSS` sites and priced points at once, whatever its size, but never all its sites.
"""

import gzip
import json
import types
import zlib
from collections.abc import Callable
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum, StrEnum
from functools import cache
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

from .model import ChargingPoint, Conditions, PriceComponent, RawTariff
from .ocpi import is_placeholder

FORMAT_VERSION = 1
MAX_AGE = timedelta(days=14)
STABLE_FOR = timedelta(days=7)
STABLE_RUNS = 5
SMALL_LOSS = 10
# In percent.
_MAX_DROP = 30
_MAX_DEVIATION = 10


@dataclass(frozen=True)
class Counts:
    sites: int
    priced_points: int


@dataclass(frozen=True)
class Result:
    """What one successful run of a source gave."""

    points: tuple[ChargingPoint, ...]
    """Without those operated by Tesla."""
    data_time: datetime
    """The moment to which the data of the source refers."""
    run_time: datetime
    counts: Counts

    def __post_init__(self) -> None:
        if self.data_time.tzinfo is None or self.run_time.tzinfo is None:
            raise ValueError("Time without time zone")


@dataclass(frozen=True)
class Drop:
    """A series of similar results that were rejected for being lower than the last good one."""

    since: datetime
    counts: Counts
    """Those of the first result of the series."""
    runs: int


@dataclass(frozen=True)
class History:
    good: Result
    drop: Drop | None = None


class Reason(StrEnum):
    NEW = "new result"
    FIRST = "first result"
    LASTING_DROP = "lower result accepted, it has been stable"
    DROP_ACCEPTED = "lower result accepted manually"
    FAILED = "source failed"
    EMPTY = "new result is empty"
    DROPPED = "new result is more than 30% lower"
    KEPT = "kept"
    """The source was not read on purpose."""


@dataclass(frozen=True)
class Choice:
    points: tuple[ChargingPoint, ...]
    """The points to publish. Empty if the source has neither a usable new result nor an earlier one."""
    data_time: datetime | None
    """That of the result used. None if there is none."""
    reason: Reason
    history: History | None
    """What to save for the next run. None if there is nothing to save."""
    expired: bool = False
    """The result used is too old: its points are published without prices."""
    sites_lost: int = 0
    """By how many sites an accepted lower result is below the one before it."""


def choose(
    new: Result | None, history: History | None, now: datetime, *, accept_drop: bool = False, tolerated_loss: int = 0
) -> Choice:
    """Which result of one source to use. `new` is None if the source failed, `history` if there is none.

    With `accept_drop=True`, a non-empty new result is accepted even when more than 30% lower than the
    previous good result (for example after an intentional change to the price rules). A loss of up to
    `tolerated_loss` sites and priced points is never a drop.
    """
    empty = new is not None and (not new.points or not new.counts.sites)
    if history is None:
        if new is None or empty:
            return Choice((), None, Reason.EMPTY if empty else Reason.FAILED, None)
        return Choice(new.points, new.data_time, Reason.FIRST, History(new))

    good = history.good
    expired = now - good.run_time > MAX_AGE
    drop = history.drop
    if new is None:
        reason = Reason.FAILED
    elif empty:
        reason, drop = Reason.EMPTY, None
    elif not is_dropped(new.counts, good.counts, tolerated_loss):
        return Choice(new.points, new.data_time, Reason.NEW, History(new))
    elif accept_drop:
        lost = max(good.counts.sites - new.counts.sites, 0)
        return Choice(new.points, new.data_time, Reason.DROP_ACCEPTED, History(new), sites_lost=lost)
    else:
        reason = Reason.DROPPED
        if drop is not None and _is_similar(new.counts, drop.counts):
            drop = replace(drop, runs=drop.runs + 1)
        else:
            drop = Drop(now, new.counts, 1)
        if expired and now - drop.since >= STABLE_FOR and drop.runs >= STABLE_RUNS:
            lost = max(good.counts.sites - new.counts.sites, 0)
            return Choice(new.points, new.data_time, Reason.LASTING_DROP, History(new), sites_lost=lost)

    points = tuple(replace(p, tariffs=()) for p in good.points) if expired else good.points
    return Choice(points, good.data_time, reason, History(good, drop), expired)


def is_dropped(new: Counts, old: Counts, tolerated_loss: int = 0) -> bool:
    pairs = (new.sites, old.sites), (new.priced_points, old.priced_points)
    return any(
        value * 100 < before * (100 - _MAX_DROP) and before - value > tolerated_loss for value, before in pairs
    )


def _is_similar(counts: Counts, first: Counts) -> bool:
    pairs = (counts.sites, first.sites), (counts.priced_points, first.priced_points)
    return all(abs(value - before) * 100 <= before * _MAX_DEVIATION for value, before in pairs)


class HistoryError(Exception):
    """The file is damaged, or was written in another format."""


def save(path: Path, history: History) -> None:
    """Writes the history. The same history always gives the same bytes."""
    # Many points share their tariffs, so each distinct tuple of tariffs is written once.
    tariffs: dict[tuple[RawTariff, ...], int] = {}
    rows = [
        [
            tariffs.setdefault(point.tariffs, len(tariffs)) if name == "tariffs" else _encode(getattr(point, name))
            for name in _field_names(ChargingPoint)
        ]
        for point in history.good.points
    ]
    document = {
        "version": FORMAT_VERSION,
        "fields": _layout(),
        "dataTime": _encode(history.good.data_time),
        "runTime": _encode(history.good.run_time),
        "counts": _encode(history.good.counts),
        "drop": _encode(history.drop),
        "tariffs": [_encode(item) for item in tariffs],
        "points": rows,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(gzip.compress(_to_json(document).encode("ascii"), mtime=0))


def load(path: Path) -> History | None:
    """None if there is no file. Raises HistoryError if it cannot be used."""
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise HistoryError(f"Cannot read {path.name}: {error.strerror}") from error
    try:
        document = json.loads(gzip.decompress(content))
        if document["version"] != FORMAT_VERSION:
            raise HistoryError(f"{path.name} has the unknown version {document['version']!r}")
        if document["fields"] != _layout():
            raise HistoryError(f"{path.name} was written for other fields of the model")
        tariffs = _decoder(tuple[tuple[RawTariff, ...], ...])(document["tariffs"])
        names = _field_names(ChargingPoint)
        hints = get_type_hints(ChargingPoint)

        def tariffs_at(index: Any) -> tuple[RawTariff, ...]:
            if type(index) is not int or index < 0:
                raise ValueError(f"Not a position: {index!r}")
            return tariffs[index]

        decoders = [tariffs_at if name == "tariffs" else _decoder(hints[name]) for name in names]
        points = tuple(
            _without_placeholder(ChargingPoint(**{n: d(v) for n, d, v in zip(names, decoders, row, strict=True)}))
            for row in document["points"]
        )
        good = Result(
            points,
            _decoder(datetime)(document["dataTime"]),
            _decoder(datetime)(document["runTime"]),
            _decoder(Counts)(document["counts"]),
        )
        drop = _decoder(Drop | None)(document["drop"])
        if drop is not None and drop.since.tzinfo is None:
            raise ValueError("Time without time zone")
        return History(good, drop)
    # ArithmeticError: an unreadable Decimal. RecursionError: deeply nested JSON.
    except (
        OSError,
        EOFError,
        zlib.error,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        ArithmeticError,
        RecursionError,
    ) as error:
        raise HistoryError(f"{path.name} is damaged: {type(error).__name__}: {error}") from error


def _without_placeholder(point: ChargingPoint) -> ChargingPoint:
    """Earlier runs have saved placeholder times as if they were real."""
    if point.updated is None or not is_placeholder(point.updated):
        return point
    return replace(point, updated=None)


def _to_json(value: Any) -> str:
    # Escaping everything beyond ASCII also keeps lone surrogates, which can be in an ID.
    return json.dumps(value, separators=(",", ":"))


@cache
def _field_names(kind: type) -> tuple[str, ...]:
    return tuple(field.name for field in fields(kind))


def _layout() -> dict[str, list[str]]:
    """The fields of each class that is written as a list of values."""
    kinds = (ChargingPoint, RawTariff, PriceComponent, Conditions, Counts, Drop)
    return {kind.__name__: list(_field_names(kind)) for kind in kinds}


def _encode(value: Any) -> Any:
    """Dataclasses become lists of their values, in the order of their fields."""
    if isinstance(value, Enum):
        return value.value
    if value is None or isinstance(value, (str, int, float)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, tuple):
        return [_encode(item) for item in value]
    if isinstance(value, frozenset):
        return sorted(_encode(item) for item in value)
    if is_dataclass(value):
        return [_encode(getattr(value, name)) for name in _field_names(type(value))]
    raise TypeError(f"Cannot be written: {value!r}")


@cache
def _decoder(hint: Any) -> Callable[[Any], Any]:
    """The reverse of `_encode` for a type of the model. Raises for a value of another type."""

    def require(value: Any, *kinds: type) -> Any:
        if type(value) not in kinds:
            raise TypeError(f"Not a {kinds[0].__name__}: {value!r}")
        return value

    origin, arguments = get_origin(hint), get_args(hint)
    if origin is types.UnionType:
        [kind] = [a for a in arguments if a is not type(None)]
        inner = _decoder(kind)
        return lambda value: None if value is None else inner(value)
    if origin in (tuple, frozenset):
        item = _decoder(arguments[0])
        return lambda value: origin(map(item, require(value, list)))
    if is_dataclass(hint):
        hints = get_type_hints(hint)
        items = [_decoder(hints[name]) for name in _field_names(hint)]
        return lambda value: hint(*(d(v) for d, v in zip(items, require(value, list), strict=True)))
    if issubclass(hint, Enum):
        return hint
    if hint is Decimal:
        return lambda value: Decimal(require(value, str))
    if hint in (datetime, date, time):
        return lambda value: hint.fromisoformat(require(value, str))
    if hint is float:
        return lambda value: require(value, float, int)
    if hint in (str, int, bool):
        return lambda value: require(value, hint)
    raise TypeError(f"Cannot be read: {hint}")
