"""Germany: OCPDB of MobiData BW, through its OCPI 3.0 interface.

Reads tariffs, tariff associations and the locations of enabled sub-sources one page at a time.

The server counts a request with `offset` or with `limit` >= 500 as a bulk request. It states these limits per
client: 60 requests per minute with bursts of 120, 3 requests in flight, `limit` at most 1000. It asks clients to
fetch one page after the other and to repeat a request after HTTP 429 with a delay, and it can answer with gzip.
`download_files` therefore requests one page at a time and pauses briefly in between. HTTP 429 also comes far below
these limits, probably from a limit that all clients share. Such blocks often end after a minute or two, and a
longer pause between pages does not prevent them. Each 429 is logged with what the server said.
"""

import gzip
import json
import logging
import math
import time
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time as day_time, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any, NamedTuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .. import ocpi
from ..download import TIMEOUT_SECONDS, USER_AGENT, DownloadError
from ..model import (
    ChargingPoint,
    ComponentKind,
    Conditions,
    Current,
    PriceComponent,
    RawTariff,
    TariffUse,
    Tax,
    normalise_evse_id,
)
from ..outline import is_inside_or_near
from ..vat import including_vat, reading_of_unlabelled
from .germany_outline import OUTLINE

SOURCE = "ocpdb"
BASE_URL = "https://api.mobidata-bw.de/ocpdb/api/ocpi/3.0"
PAGE_SIZE = 1000
PAGE_PAUSE_SECONDS = 5
"""Pause between two pages."""
UNSTATED_RATE_LIMIT_PAUSES_SECONDS = (60, 120, 300, 600, 1200)
"""Waits after consecutive HTTP 429 for one page if the server does not say how long. The last one repeats, since
blocks of about 20 minutes and more were seen."""
MAX_ATTEMPTS = 4
"""For other failures of the same page. After HTTP 429 only the time for all pages is limited, since a block can
last longer than a few pauses."""
LONGEST_RETRY_AFTER_SECONDS = 3600
"""If the server asks for a longer pause, it is not asked again."""
MAX_DOWNLOAD_SECONDS = 4 * 3600
"""For all pages with their pauses. A complete download has about 63 pages with 160 MB, 13 MB with gzip."""

ENABLED_SUB_SOURCES: tuple[str, ...] = (
    # Preferred over datex2_e_clearing_net, which is +0.02 EUR/kWh net higher on shared EVSEs.
    "datex2_ecomovement",
    "datex2_chargecloud",
    "datex2_enbw",
    "datex2_smatrics",
    "datex2_ewe",
    "datex2_inergia",
    "datex2_taubert",
    "datex2_wirelane",
    # Net, 19% VAT. Not used at the prefixes below. Most points have two tariffs without a sign which one applies.
    # `with_assigned_tariffs` chooses by the operator's feed, never by the current: DELETE000101-114 contradicts AC < DC.
    "datex2_e_clearing_net",
)
"""Enabled sub-sources in deduplication preference order (first wins).

Excluded on purpose: datex2_tesla (Tesla), datex2_eulektro and datex2_midorion (NO_LICENSE),
eaaze_pbw, heilbronn_neckarbogen and ochp_albwerk (no publisher licence), opendata_swiss (read
directly by sources/switzerland.py outside ODbL), and bnetza_api (register without tariffs).
"""

_LOG = logging.getLogger("ev_price_data.ocpdb")
_LOGGED_BODY_CHARACTERS = 300
_MAX_PAGES = 200
_PLAUSIBLE_KW = (1, 2000)
_NOT_IN_USE = {"REMOVED", "PLANNED"}
_GERMANY = {"DEU", "DE"}
_BORDER_MARGIN_KM = 5
"""How far outside the outline a position may be. More than the simplification of the outline, so that no
point in Germany is lost; points just across the border can pass."""
_CHUNK = 1 << 20
_UNKNOWN_TARIFF = RawTariff("", (PriceComponent(ComponentKind.ENERGY, None),), use=TariffUse.AD_HOC)
"""Makes the price of a point unknown, whatever other tariffs it has."""
_ASSIGNED_SUB_SOURCE = "datex2_e_clearing_net"
"""OCPDB lists all prices of a station at each of its points here, and drops which one the feed assigns to the point."""
_ASSIGNMENT_TOLERANCE = Decimal("0.001")
"""In EUR/kWh. The export rounds to four decimal places."""
_SWM_PREFIX, _SWM_LOOKUP_PREFIX = "DELISE", "CO"
"""SWM only: OCPDB has the ID `DELISECO1` where the export has `CO_1`. As such a short ID could also be that of another
charger, the entry must agree in current, power and position."""
_SWM_POWER_TOLERANCE_KW = 2
_SWM_RADIUS_M = 100
_METRES_PER_DEGREE = 111_195
_SURCHARGED_E_CLEARING_PREFIXES = ("DEGFX", "DEMBL", "DEMBT", "DEVIA")
"""EVSE ID prefixes where datex2_e_clearing_net is 0.02 EUR/kWh net above datex2_ecomovement.

On every EVSE that both list, of these operators the price differs by that amount. None of them belongs to
Ladenetz, so the surcharge is not limited to it. The export of the same platform (mob-echs) carries the
surcharged value too, so agreement with it says nothing.
"""
_UNCHECKED_E_CLEARING_PREFIXES = ("DEQPA", "DEMBY")
"""Q-Park and MBLTY: only datex2_e_clearing_net lists them, so their prices cannot be compared and may carry
the surcharge. Unknown until checked against a price that the operator publishes."""


class _Doubted(NamedTuple):
    operator: str
    prefixes: tuple[str, ...]
    """Starts of normalised EVSE IDs."""
    names: tuple[str, ...]
    """Starts of the operator name, in lower case."""
    current: Current | None = None
    """None for both. A point of unknown current counts as this one."""


# Operators whose prices in datex2_ecomovement contradict what they publish themselves, for reasons not yet
# known. That sub-source has the stricter list below. The rows here make their prices unknown in all other
# sub-sources too, so that no other listing of the same charger brings them back.
# The amounts are in EUR/kWh, as read on 2026-12-25 from datex2_ecomovement and from the operator. Remove
# a row once the difference is explained.
_DOUBTED_PRICES = (
    # 0.958 against 0.79.
    _Doubted("Aral pulse", ("DEBPE",), ("aral pulse",)),
    # 0.785 and 0.610 against 0.49. A few other operators use the TEAG prefix and are included.
    _Doubted("TEAG", ("DETMO",), ("teag",)),
    # 0.547, 0.607 and 0.666 against 0.49, 0.52 and 0.55. By name only: the EVSE IDs are those of a
    # platform that other operators use too.
    _Doubted("ENTEGA", (), ("entega",)),
    # 0.833 against 0.79.
    _Doubted("JOLT", ("DEJEG",), ("jolt",)),
    # 0.5296 against 0.59 and 0.64 in Eliso's own feed.
    _Doubted("Eliso", ("DEELI",), ("eliso",)),
    # 0.6545 and 0.9401 against 0.59 and 0.69 in its own feed. EnBW itself has other EVSE IDs and is not affected.
    _Doubted("EnBW ODR", ("DEODR",), ("enbw odr", "enbw ostwürttemberg")),
    # 0.8925 against 0.49 to 0.69 in its own feed. By EVSE ID only: unrelated companies have names that begin alike.
    _Doubted("Westfalen", ("DEWAG",), (), Current.DC),
    # 0.833 against 0.49 at eight sites, and too high at the others too as far as known.
    _Doubted("Citywatt", ("DECIW", "DECWC"), ("citywatt",), Current.DC),
    # Read on 2026-12-26 from datex2_ewe: DC 0.85, while EWE's own pages state both 0.52 and 0.84.
    _Doubted("EWE Go", ("DEEWE",), ("de*ewe", "ewe go")),
)


class _Announced(NamedTuple):
    """A price including VAT that an operator has announced to change."""

    operator: str
    """The whole name, in any case."""
    current: Current
    """A point of unknown current counts as this one."""
    price: Decimal
    """The old price in EUR/kWh."""
    until: date
    """The first local day on which the old price is no longer valid."""


# A tariff that states the old price ends on that day. Whatever other price the source states is used as usual.
# The partners in Stadtwerke Stuttgart's network, such as the airport, have other names and prices of their own.
_ANNOUNCED_CHANGES = (
    # To 0.52 (AC) and 0.62 (DC), as its page states (read on 2027-01-01).
    _Announced("Stadtwerke Stuttgart GmbH", Current.AC, Decimal("0.49"), date(2027, 1, 1)),
    _Announced("Stadtwerke Stuttgart GmbH", Current.DC, Decimal("0.59"), date(2027, 1, 1)),
)
_ROUNDING = Decimal("0.005")


class _Confirmed(NamedTuple):
    """A price including VAT that an operator publishes for paying without a contract."""

    operator: str
    """The whole name, in any case."""
    checked: date
    """When the price was compared with the one the operator publishes."""
    current: Current | None
    """None for both."""
    prices: tuple[Decimal, ...]
    """In EUR/kWh."""
    from_kw: float = 0
    below_kw: float = math.inf
    prefix: str = ""
    """Start of the normalised EVSE ID, if the price is not confirmed for all points of the operator."""
    until: date | None = None
    """The first local day on which the price is no longer valid, if known."""
    since: date | None = None
    """The first local day on which the price is valid, if it is announced and not valid yet."""


_CONFIRMED_SUB_SOURCE = "datex2_ecomovement"
_CONFIRMED_TOLERANCE = Decimal("0.01")
_WITHOUT_CONTRACT = (TariffUse.AD_HOC, TariffUse.UNSTATED)
_CHECKED = date(2027, 1, 1)
_CHECKED_BEFORE = date(2026, 12, 25)
"""For prices that the operator's page did not state any more, or not completely, at `_CHECKED`."""
DIFFERS_FROM_CONFIRMED = "differs from the one confirmed"
"""Part of the problem that counts the prices for which `_CONFIRMED_PRICES` may need a new check."""

# The only prices used from datex2_ecomovement, because many others there differ from what the operators
# charge without a contract. If the price of a point differs from the one here, it is unknown and counted.
# Compare it with the operator's page then, and correct the row only if the operator confirms the new price.
# If the source is lower by no more than the tolerance, the price here is published.
# Of several rows for the same point, each tariff uses the first one that has its price, for as long as that is valid.
#
# Left out although the amounts were found: Vattenfall DC, where 0.39 is an offer until 2026-12-31 at some
# sites only, and ORLEN, whose minimum of 3.45 EUR per session is missing in the source.
_CONFIRMED_PRICES = (
    _Confirmed("Allego", _CHECKED, Current.AC, (Decimal("0.60"),)),
    _Confirmed("Allego", _CHECKED, Current.DC, (Decimal("0.66"),), below_kw=51),
    _Confirmed("Allego", _CHECKED, Current.DC, (Decimal("0.76"),), from_kw=51),
    _Confirmed("E-Werk Mittelbaden", _CHECKED, Current.AC, (Decimal("0.476"),)),
    _Confirmed("E-Werk Mittelbaden", _CHECKED, Current.DC, (Decimal("0.65"),)),
    # https://www.fastnedcharging.com/de/laden/tarife announces the new price for 2027-01-05.
    _Confirmed("Fastned", _CHECKED, None, (Decimal("0.69"),), until=date(2027, 1, 5)),
    _Confirmed("Fastned", _CHECKED, None, (Decimal("0.75"),), since=date(2027, 1, 5)),
    # The price depends on the site. It is published although the operator's page mentions a fee for blocking
    # from 0.10 EUR/min after 60 minutes that the source lacks and that may not apply in Germany. The app says so.
    _Confirmed("IONITY", _CHECKED_BEFORE, Current.DC, (Decimal("0.72"), Decimal("0.76"))),
    # Since 2027-01-01, from https://filiale.kaufland.de/service/e-ladestationen.html.
    _Confirmed("Kaufland", _CHECKED, Current.AC, (Decimal("0.46"),)),
    _Confirmed("Kaufland", _CHECKED, Current.DC, (Decimal("0.53"),), below_kw=150),
    _Confirmed("Kaufland", _CHECKED, Current.DC, (Decimal("0.56"),), from_kw=150),
    _Confirmed("Mer Germany", _CHECKED, Current.AC, (Decimal("0.58"),), below_kw=50),
    _Confirmed("Mer Germany", _CHECKED, Current.DC, (Decimal("0.69"),), from_kw=50, below_kw=76),
    _Confirmed("Mer Germany", _CHECKED, Current.DC, (Decimal("0.79"),), from_kw=76),
    # Points with other prefixes are mostly at customers, who can have other prices.
    _Confirmed("TotalEnergies", _CHECKED_BEFORE, Current.DC, (Decimal("0.59"),), below_kw=51, prefix="DETCB"),
    _Confirmed("TotalEnergies", _CHECKED_BEFORE, Current.DC, (Decimal("0.79"),), from_kw=150, prefix="DETCB"),
    _Confirmed("Vattenfall InCharge", _CHECKED, Current.AC, (Decimal("0.47"),)),
)


class _Skip(Exception):
    """The point cannot be used, for the reason given."""


class DownloadGivenUp(DownloadError):
    """The server must not be asked for anything more, whatever is still missing."""


@dataclass(frozen=True)
class _Tariff:
    tariff: RawTariff
    updated: datetime | None


@dataclass(frozen=True)
class _Association:
    tariff_id: str
    use: TariffUse
    valid_from: datetime | None
    valid_until: datetime | None
    updated: datetime | None


type _Key = tuple[str, str]
"""Sub-source and internal ID (tariff ID or EVSE UID)."""


@dataclass
class _Progress:
    """What one download of all pages has done so far."""

    page_pause: float
    sleep: Callable[[float], None]
    clock: Callable[[], float]
    start: float
    pages: int = 0
    wire_bytes: int = 0
    json_bytes: int = 0
    rate_limits: int = 0
    rate_limit_seconds: float = 0

    @property
    def end(self) -> float:
        return self.start + MAX_DOWNLOAD_SECONDS

    def wait(self, seconds: float) -> None:
        if self.clock() + seconds > self.end:
            raise DownloadGivenUp(f"{BASE_URL}: not finished within {MAX_DOWNLOAD_SECONDS} s")
        self.sleep(seconds)


class _Answer(NamedTuple):
    total: str | None
    """The X-Total-Count header: the number of items of all pages of the query."""
    wire_bytes: int
    json_bytes: int
    seconds: float


def download_files(
    directory: Path,
    *,
    sub_sources: Sequence[str] = ENABLED_SUB_SOURCES,
    pause_seconds: float = PAGE_PAUSE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[Path], list[Path], dict[str, list[Path] | Exception]]:
    """Downloads tariffs, tariff associations and each sub-source's locations strictly sequentially.

    Returns `(tariff_pages, association_pages, location_pages_by_sub_source)`. A sub-source has either all
    its pages or the reason why they are not complete. Then the next one is read, unless the server must not
    be asked any more: if a pause would end more than `MAX_DOWNLOAD_SECONDS` after the start, or if the server
    asks for one longer than `LONGEST_RETRY_AFTER_SECONDS`. Raises if tariffs or associations are not
    complete, because then the prices of all sub-sources could be wrong or missing.
    """
    progress = _Progress(pause_seconds, sleep, clock, clock())
    tariffs = _download_pages("tariffs", "", directory, progress)
    associations = _download_pages("tariff-associations", "", directory, progress)
    locations: dict[str, list[Path] | Exception] = {}
    not_read: list[str] = []
    for number, sub_source in enumerate(sub_sources):
        pages_before = progress.pages
        try:
            locations[sub_source] = _download_pages("locations", sub_source, directory, progress)
        except Exception as error:  # One sub-source failing must never affect another one.
            locations[sub_source] = error
            not_read.append(f"{sub_source} (failed after {progress.pages - pages_before} pages: {error})")
            if isinstance(error, DownloadGivenUp):
                not_started = sub_sources[number + 1 :]
                locations |= dict.fromkeys(not_started, error)
                not_read += [f"{name} (not started)" for name in not_started]
                break
    if not_read:
        complete = [name for name, pages in locations.items() if not isinstance(pages, Exception)]
        _LOG.warning("complete: %s; not complete: %s", ", ".join(complete) or "none", ", ".join(not_read))
    _LOG.info(
        "download %s: %d pages, %.1f MB received (%.1f MB of JSON), %d answers with HTTP 429, "
        "%.0f s waited for them, %.0f s in total",
        "ended with a part of the sub-sources" if not_read else "complete",
        progress.pages,
        progress.wire_bytes / 1e6,
        progress.json_bytes / 1e6,
        progress.rate_limits,
        progress.rate_limit_seconds,
        clock() - progress.start,
    )
    return tariffs, associations, locations


def _download_pages(endpoint: str, sub_source: str, directory: Path, progress: _Progress) -> list[Path]:
    """All pages of one query. Raises if one is missing."""
    prefix = f"{endpoint}-{sub_source}" if sub_source else endpoint
    query = f"&source_uid={sub_source}" if sub_source else ""
    pages: list[Path] = []
    offset = 0
    for _ in range(_MAX_PAGES):
        if progress.pages and progress.page_pause:
            progress.wait(progress.page_pause)
        path = directory / f"{prefix}-{offset:07d}.json"
        name = " ".join(filter(None, (endpoint, sub_source, f"offset {offset}")))
        url = f"{BASE_URL}/{endpoint}?limit={PAGE_SIZE}&offset={offset}{query}"
        answer = _download_page(url, path, name, progress)
        payload = _payload(path)
        items = payload["items"]
        pages.append(path)
        progress.pages += 1
        progress.wire_bytes += answer.wire_bytes
        progress.json_bytes += answer.json_bytes
        _LOG.info(
            "page %d, %s: %d items (query total %s), %.2f MB received (%.2f MB of JSON), request %.1f s, "
            "%.0f s since start",
            progress.pages,
            name,
            len(items),
            answer.total or "not stated",
            answer.wire_bytes / 1e6,
            answer.json_bytes / 1e6,
            answer.seconds,
            progress.clock() - progress.start,
        )
        next_offset = payload.get("next_offset")
        if not items or not isinstance(next_offset, int) or isinstance(next_offset, bool) or next_offset <= offset:
            total = payload.get("total_count")
            if isinstance(total, int) and offset + len(items) < total:
                raise ValueError(f"The pages end after {offset + len(items)} of {total} items: {prefix}")
            return pages
        offset = next_offset
    raise ValueError(f"More than {_MAX_PAGES} pages: {prefix}")


def _download_page(url: str, target: Path, name: str, progress: _Progress) -> _Answer:
    part = target.with_name(target.name + ".part")
    page = f"page {progress.pages + 1}, {name}"
    try:
        failures = 0
        rate_limits_in_a_row = 0
        while True:
            started = progress.clock()
            try:
                headers, wire_bytes, json_bytes = _fetch(url, part)
            except HTTPError as error:
                body = _error_body(error)
                error.close()
                if error.code != 429 and error.code < 500:
                    raise DownloadError(f"{url}: status {error.code}") from error
                pause = _requested_pause(error.headers.get("Retry-After"))
                if error.code == 429:
                    if pause is None:
                        steps = UNSTATED_RATE_LIMIT_PAUSES_SECONDS
                        pause = steps[min(rate_limits_in_a_row, len(steps) - 1)]
                    rate_limits_in_a_row += 1
                    progress.rate_limits += 1
                    # A server that asks for no or a very short pause is still not asked faster than for pages.
                    pause = max(pause, progress.page_pause)
                    _log_rate_limit(page, error, body, pause, progress)
                else:
                    rate_limits_in_a_row = 0
                    failures += 1
                problem: Exception = error
            except (OSError, HTTPException) as error:
                rate_limits_in_a_row = 0
                failures += 1
                pause, problem = None, error
            else:
                part.replace(target)
                return _Answer(headers.get("X-Total-Count"), wire_bytes, json_bytes, progress.clock() - started)
            if pause is None:
                pause = 5 * 2 ** (failures - 1)
            if failures == MAX_ATTEMPTS or pause > LONGEST_RETRY_AFTER_SECONDS:
                kind = DownloadError if pause <= LONGEST_RETRY_AFTER_SECONDS else DownloadGivenUp
                raise kind(f"{url}: {problem} (failure {failures})") from problem
            rate_limited = isinstance(problem, HTTPError) and problem.code == 429
            if not rate_limited:
                _LOG.warning("%s: request failed (%s), next attempt in %.0f s", page, problem, pause)
            progress.wait(pause)
            if rate_limited:
                progress.rate_limit_seconds += pause
    finally:
        part.unlink(missing_ok=True)


def _log_rate_limit(page: str, error: HTTPError, body: bytes, pause: float, progress: _Progress) -> None:
    """Logs what helps to find out which limit answered, and what happens next."""
    shown = ("retry-after", "x-retry-in", "server", "via")
    headers = "; ".join(
        f"{header}: {value}"
        for header, value in error.headers.items()
        if header.lower() in shown or header.lower().startswith(("ratelimit", "x-ratelimit"))
    )
    if pause > LONGEST_RETRY_AFTER_SECONDS or progress.clock() + pause > progress.end:
        then = f"giving up, a wait of {pause:.0f} s is too long"
    else:
        next_attempt = datetime.now(UTC) + timedelta(seconds=pause)
        then = f"waiting {pause:.0f} s, next attempt at {next_attempt:%Y-%m-%d %H:%M:%S} UTC"
    _LOG.warning(
        "%s: HTTP 429, Retry-After %s, headers [%s], body %r; %s",
        page,
        error.headers.get("Retry-After", "not sent"),
        headers,
        " ".join(body.decode("utf-8", "replace")[:_LOGGED_BODY_CHARACTERS].split()),
        then,
    )


def _error_body(error: HTTPError) -> bytes:
    """The start of the answer of a refused request, empty if it cannot be read."""
    try:
        body = error.read(_CHUNK)
        if error.headers.get("Content-Encoding") == "gzip":
            # Not gzip.decompress: a long body is cut off above.
            body = zlib.decompressobj(wbits=31).decompress(body, _CHUNK)
    except (OSError, HTTPException, zlib.error):
        return b""
    return body


def _fetch(url: str, target: Path) -> tuple[Any, int, int]:
    """Writes the JSON to `target`. Returns the headers, the bytes received and the bytes of the JSON."""
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Accept-Encoding": "gzip"})
    with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        received = bytearray()
        while chunk := response.read(_CHUNK):
            received += chunk
        expected = response.headers.get("Content-Length")
        if expected is not None and len(received) != int(expected):
            raise ConnectionError(f"{len(received)} of {expected} bytes received")
        content: bytes | bytearray = received
        if response.headers.get("Content-Encoding") == "gzip":
            try:
                content = gzip.decompress(received)
            except (OSError, EOFError, zlib.error) as error:
                raise ConnectionError(f"broken gzip answer: {error}") from error
        target.write_bytes(content)
        return response.headers, len(received), len(content)


def _requested_pause(retry_after: str | None) -> float | None:
    if retry_after is None:
        return None
    if retry_after.strip().isdecimal():
        return float(int(retry_after))
    try:
        moment = parsedate_to_datetime(retry_after)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - datetime.now(UTC)).total_seconds())


def read_points(
    tariffs: Sequence[Path],
    associations: Sequence[Path],
    locations_by_source: Mapping[str, Sequence[Path]],
    problems: Counter[str],
) -> Iterator[ChargingPoint]:
    """All usable German charging points from the given sub-sources, in mapping order.

    Sub-source ordering matters for downstream deduplication: pass `datex2_ecomovement` before
    `datex2_e_clearing_net`. Duplicate EVSE IDs within the same sub-source keep the newest entry.
    """
    enabled = set(locations_by_source)
    by_tariff = _tariffs((item for path in tariffs for item in _items(path)), enabled, problems)
    by_evse = _associations((item for path in associations for item in _items(path)), enabled, problems)
    for sub_source, paths in locations_by_source.items():
        yield from _read_sub_source(sub_source, paths, by_tariff, by_evse, problems)


def with_current_rules(points: Iterable[ChargingPoint], problems: Counter[str]) -> Iterator[ChargingPoint]:
    """Points of an earlier run as the rules for positions and prices leave them today.

    Points that already follow the rules stay the same.
    """
    for point in points:
        if is_inside_or_near(OUTLINE, point.latitude, point.longitude, _BORDER_MARGIN_KM):
            yield _with_price_rules(point, problems)
        else:
            problems["point: position not in Germany"] += 1


def with_assigned_tariffs(
    points: Iterable[ChargingPoint], lookup: Iterable[ChargingPoint], now: datetime, problems: Counter[str]
) -> Iterator[ChargingPoint]:
    """The points, those of `datex2_e_clearing_net` with the tariff that the operator's feed assigns to them.

    `lookup` has the points of that feed as another source gives them, with only the assigned price. It says which
    of the tariffs that are valid at `now` applies: the one with the same price per kWh including VAT. The tariff itself
    stays as OCPDB states it, with all its fees. Without a match all tariffs stay, so `price_of` finds no price if they
    contradict each other. So it does if several match and have different fees.
    """
    entries: dict[str, list[ChargingPoint]] = defaultdict(list)
    for entry in lookup:
        if entry.matching_id is not None:
            entries[entry.matching_id].append(entry)
    for point in points:
        competing = _competing_tariffs(point, now)
        if len(competing) < 2:
            yield point
            continue
        price = _assigned_price(point, entries)
        matching = [] if price is None else [t for t in competing if _has_energy_price(point, t, price)]
        if price is None:
            problems["point: several tariffs, no assigned price known"] += 1
        elif not matching:
            problems["point: several tariffs, none with the assigned price"] += 1
        else:
            problems["point: tariff chosen by the assigned price"] += 1
            point = replace(point, tariffs=tuple(t for t in point.tariffs if t in matching or t not in competing))
        yield point


def with_first_tariffs(points: Iterable[ChargingPoint], now: datetime) -> Iterator[ChargingPoint]:
    """The points, with only the first of the tariffs between which `with_assigned_tariffs` chooses.

    Only for counting: a point whose price depends on the choice counts as one with a price.
    """
    for point in points:
        others = _competing_tariffs(point, now)[1:]
        yield replace(point, tariffs=tuple(t for t in point.tariffs if t not in others)) if others else point


def _competing_tariffs(point: ChargingPoint, now: datetime) -> list[RawTariff]:
    """The tariffs for paying without a contract that are valid at `now`, if OCPDB lost which one applies."""
    if point.sub_source != _ASSIGNED_SUB_SOURCE or _UNKNOWN_TARIFF in point.tariffs:
        return []
    valid = [
        t
        for t in point.tariffs
        if (t.valid_from is None or t.valid_from <= now) and (t.valid_until is None or now < t.valid_until)
    ]
    # As in `price_of`, one that is marked as ad hoc goes before one without a mark.
    return [t for t in valid if t.use is TariffUse.AD_HOC] or [t for t in valid if t.use is TariffUse.UNSTATED]


def _assigned_price(point: ChargingPoint, entries: Mapping[str, Sequence[ChargingPoint]]) -> Decimal | None:
    """The only price per kWh of the entries for this point, None if there is none or more than one."""
    evse_id = point.matching_id or ""
    found = entries.get(evse_id, ())
    if not found and evse_id.startswith(_SWM_PREFIX + _SWM_LOOKUP_PREFIX):
        found = [e for e in entries.get(evse_id.removeprefix(_SWM_PREFIX), ()) if _is_same_charger(point, e)]
        if len(found) != 1:
            return None
    if any(t.unsupported for entry in found for t in entry.tariffs):
        return None
    amounts = {amount for entry in found for amount in _energy_amounts(entry)}
    return next(iter(amounts)) if len(amounts) == 1 else None


def _is_same_charger(point: ChargingPoint, entry: ChargingPoint) -> bool:
    if point.current is None or point.power_kw is None or entry.power_kw is None:
        return False
    north = (point.latitude - entry.latitude) * _METRES_PER_DEGREE
    east = (point.longitude - entry.longitude) * _METRES_PER_DEGREE * math.cos(math.radians(point.latitude))
    return (
        point.current is entry.current
        and abs(point.power_kw - entry.power_kw) <= _SWM_POWER_TOLERANCE_KW
        and math.hypot(north, east) <= _SWM_RADIUS_M
    )


def _has_energy_price(point: ChargingPoint, tariff: RawTariff, price: Decimal) -> bool:
    amounts = (_with_vat(point, tariff, c) for c in tariff.components if c.kind is ComponentKind.ENERGY)
    return any(amount is not None and abs(amount - price) <= _ASSIGNMENT_TOLERANCE for amount in amounts)


def _read_sub_source(
    sub_source: str,
    paths: Sequence[Path],
    by_tariff: Mapping[_Key, _Tariff],
    by_evse: Mapping[_Key, list[_Association]],
    problems: Counter[str],
) -> Iterator[ChargingPoint]:
    points: list[ChargingPoint] = []
    newest: dict[str, tuple[datetime, int]] = {}
    seen_locations: set[str] = set()
    for path in paths:
        for location in _items(path):
            if not isinstance(location, dict):
                problems["location: unreadable"] += 1
                continue
            loc_id = _text(location.get("id"))
            if loc_id is not None:
                if loc_id in seen_locations:
                    problems["location: listed twice"] += 1
                    continue
                seen_locations.add(loc_id)
            for evse in _evses(location, problems):
                try:
                    point = _point(sub_source, location, evse, by_tariff, by_evse, problems)
                except _Skip as reason:
                    problems[str(reason)] += 1
                    continue
                except (AttributeError, TypeError, ValueError):
                    problems["point: unreadable"] += 1
                    continue
                if point.matching_id is not None:
                    changed = _moment(evse.get("last_updated")) or datetime.min.replace(tzinfo=UTC)
                    previous = newest.get(point.matching_id)
                    if previous is not None:
                        problems["point: EVSE ID occurs twice"] += 1
                    if previous is None or changed > previous[0]:
                        newest[point.matching_id] = changed, len(points)
                points.append(point)
    for index, point in enumerate(points):
        if point.matching_id is None or newest[point.matching_id][1] == index:
            yield point


def _payload(path: Path) -> Mapping[str, Any]:
    with path.open("rb") as file:
        payload = json.load(file, parse_float=Decimal)
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError(f"No list of items: {path.name}")
    return payload


def _items(path: Path) -> list[Any]:
    return _payload(path)["items"]


def _evses(location: Mapping[str, Any], problems: Counter[str]) -> list[Any]:
    pools = location.get("charging_pool")
    if not isinstance(pools, list):
        problems["location: unreadable"] += 1
        return []
    result: list[Any] = []
    for pool in pools:
        if not isinstance(pool, dict) or not isinstance(pool.get("evses") or [], list):
            problems["location: unreadable"] += 1
            continue
        result.extend(pool.get("evses") or [])
    return result


def _point(
    sub_source: str,
    location: Mapping[str, Any],
    evse: Any,
    by_tariff: Mapping[_Key, _Tariff],
    by_evse: Mapping[_Key, list[_Association]],
    problems: Counter[str],
) -> ChargingPoint:
    if not isinstance(evse, dict):
        raise _Skip("point: unreadable")
    if location.get("publish") is not True:
        raise _Skip("point: not for publication")
    if evse.get("status") in _NOT_IN_USE:
        raise _Skip("point: removed or planned")
    country = _text(location.get("country"))
    if country is not None and country.upper() not in _GERMANY:
        raise _Skip("point: position not in Germany")
    latitude, longitude = _position(location.get("coordinates"))
    if not is_inside_or_near(OUTLINE, latitude, longitude, _BORDER_MARGIN_KM):
        raise _Skip("point: position not in Germany")
    connectors = [c for c in evse.get("connectors") or [] if isinstance(c, dict)]
    power, current = _power_and_current(connectors)
    uid = _text(evse.get("uid"))
    evse_id = _text(evse.get("evse_id"))
    used, updated = _tariffs_of(sub_source, uid, by_tariff, by_evse, problems)
    operator = location.get("operator") if isinstance(location.get("operator"), dict) else {}
    point = ChargingPoint(
        source=SOURCE,
        sub_source=sub_source,
        country="DE",
        time_zone="Europe/Berlin",
        latitude=latitude,
        longitude=longitude,
        # Not every live status interface of OCPDB states its own `uid`, which the tariff associations use.
        point_id=_text(evse.get("original_uid")) or uid,
        evse_id=evse_id,
        operator=_text(operator.get("name")),
        party=_party(operator.get("emobility_uid")),
        site_name=_text(location.get("name")),
        power_kw=power,
        current=current,
        updated=updated or _moment(evse.get("last_updated")),
        tariffs=used,
    )
    return _with_price_rules(point, problems)


def _with_price_rules(point: ChargingPoint, problems: Counter[str]) -> ChargingPoint:
    """The point without a price that cannot be trusted. Applying the rules again changes nothing."""
    point = replace(point, tariffs=tuple(_with_continuing_fees(t) for t in point.tariffs))
    if point.sub_source == _CONFIRMED_SUB_SOURCE:
        return _with_confirmed_price(point, problems)
    trusted = True
    if point.sub_source == _ASSIGNED_SUB_SOURCE and (issue := _e_clearing_issue(point.evse_id)) is not None:
        problems[f"point: e-clearing.net {issue}"] += 1
        trusted = False
    if (doubted := _doubted_operator(point)) is not None:
        problems[f"point: price of {doubted} doubted"] += 1
        trusted = False
    return _with_announced_end(point, problems) if trusted else replace(point, tariffs=(_UNKNOWN_TARIFF,))


def _with_announced_end(point: ChargingPoint, problems: Counter[str]) -> ChargingPoint:
    """The point with each tariff that states an old price of `_ANNOUNCED_CHANGES` ending when that price does."""
    name = (point.operator or "").casefold()
    for change in _ANNOUNCED_CHANGES:
        if name != change.operator.casefold() or point.current not in (None, change.current):
            continue
        # A limit and not a check of today's date, because an earlier result can be published later.
        end = datetime.combine(change.until, day_time(), ZoneInfo(point.time_zone))
        tariffs = tuple(
            replace(t, valid_until=_earlier(t.valid_until, end)) if _states(point, t, change.price) else t
            for t in point.tariffs
        )
        if tariffs != point.tariffs:
            problems[f"point: price of {change.operator} ends on {change.until}"] += 1
            point = replace(point, tariffs=tariffs)
    return point


def _states(point: ChargingPoint, tariff: RawTariff, price: Decimal) -> bool:
    """Whether the tariff can apply without a contract and has this price per kWh, including VAT."""
    if tariff.use not in _WITHOUT_CONTRACT:
        return False
    amounts = (_with_vat(point, tariff, c) for c in tariff.components if c.kind is ComponentKind.ENERGY)
    return any(amount is not None and abs(amount - price) < _ROUNDING for amount in amounts)


def _with_continuing_fees(tariff: RawTariff) -> RawTariff:
    """The tariff without the fees of 0 that are listed after a paid fee of the same kind and start later.

    Such a 0 may be where the fee stops, which the source does not say. The fee is taken to continue, so that
    a session is never announced as cheaper than it is. A 0 from the same minute as the fee stays, as do
    fees of different amounts and fees with further conditions: their price stays unknown.
    """
    removed: set[int] = set()
    for kind in (ComponentKind.CHARGING, ComponentKind.IDLE):
        components = [(i, c) for i, c in enumerate(tariff.components) if c.kind is kind]
        paid = [(i, c) for i, c in components if c.price]
        if len({(c.price, c.step_seconds) for _, c in paid}) != 1 or not all(_starts_only(c) for _, c in paid):
            continue
        removed.update(
            index
            for index, zero in components
            if zero.price == 0
            and _starts_only(zero)
            and any(i < index and c.conditions.from_minute < zero.conditions.from_minute for i, c in paid)
        )
    if not removed:
        return tariff
    return replace(tariff, components=tuple(c for i, c in enumerate(tariff.components) if i not in removed))


def _starts_only(component: PriceComponent) -> bool:
    """Whether the only condition is the minute of the session from which the component applies."""
    return component.conditions == Conditions(from_minute=component.conditions.from_minute)


def _with_confirmed_price(point: ChargingPoint, problems: Counter[str]) -> ChargingPoint:
    """The point with its price unknown unless it equals one of `_CONFIRMED_PRICES`, and only as long as that is valid.

    A price that is slightly lower than the confirmed one is replaced by it. Every price per kWh counts, including those that apply only at certain times or from a later date.
    """
    if not _energy_amounts(point):
        return point
    rows = _confirmed_for(point)
    if not rows:
        problems["point: price not confirmed by the operator"] += 1
        return replace(point, tariffs=(_UNKNOWN_TARIFF,))
    tariffs = []
    limits: set[str] = set()
    for tariff in point.tariffs:
        amounts = _energy_amounts(replace(point, tariffs=(tariff,)))
        if not amounts and tariff.use in _WITHOUT_CONTRACT:
            amounts = {None for c in tariff.components if c.kind is ComponentKind.ENERGY}
        if not amounts:
            tariffs.append(tariff)
            continue
        row = next((row for row in rows if all(_is_confirmed(amount, row) for amount in amounts)), None)
        if row is None:
            problems[f"point: price of {rows[0].operator} {DIFFERS_FROM_CONFIRMED} on {rows[0].checked}"] += 1
            return replace(point, tariffs=(_UNKNOWN_TARIFF,))
        # Limits and not a check of today's date, because an earlier result can be published later.
        zone = ZoneInfo(point.time_zone)
        if row.until is not None:
            limits.add(f"point: price of {row.operator} confirmed only until {row.until}")
            end = datetime.combine(row.until, day_time(), zone)
            tariff = replace(tariff, valid_until=_earlier(tariff.valid_until, end))
        if row.since is not None:
            limits.add(f"point: price of {row.operator} confirmed only from {row.since}")
            tariff = replace(tariff, valid_from=_later(tariff.valid_from, datetime.combine(row.since, day_time(), zone)))
        [tariff] = _not_below(row.prices, replace(point, tariffs=(tariff,))).tariffs
        tariffs.append(tariff)
    problems.update(limits)
    return replace(point, tariffs=tuple(tariffs))


def _is_confirmed(amount: Decimal | None, row: _Confirmed) -> bool:
    return amount is not None and any(abs(amount - price) <= _CONFIRMED_TOLERANCE for price in row.prices)


def _not_below(prices: Sequence[Decimal], point: ChargingPoint) -> ChargingPoint:
    """The point with every price per kWh that is below the nearest confirmed one replaced by that one."""

    def component(tariff: RawTariff, c: PriceComponent) -> PriceComponent:
        amount = _with_vat(point, tariff, c) if c.kind is ComponentKind.ENERGY else None
        if amount is None:
            return c
        nearest = min(prices, key=lambda price: abs(price - amount))
        return replace(c, price=nearest, tax=Tax.GROSS, vat_percent=None) if amount < nearest else c

    return replace(
        point,
        tariffs=tuple(
            replace(t, components=tuple(component(t, c) for c in t.components)) if t.use in _WITHOUT_CONTRACT else t
            for t in point.tariffs
        ),
    )


def _confirmed_for(point: ChargingPoint) -> list[_Confirmed]:
    name = (point.operator or "").casefold()
    return [
        confirmed
        for confirmed in _CONFIRMED_PRICES
        if name == confirmed.operator.casefold()
        and confirmed.current in (None, point.current)
        and point.power_kw is not None
        and confirmed.from_kw <= point.power_kw < confirmed.below_kw
        and (point.matching_id or "").startswith(confirmed.prefix)
    ]


def _energy_amounts(point: ChargingPoint) -> set[Decimal | None]:
    """All prices per kWh of the tariffs that can apply without a contract, including VAT. None is one that is unknown.

    Empty if no price is stated at all.
    """
    stated = [
        (tariff, component)
        for tariff in point.tariffs
        if tariff.use in _WITHOUT_CONTRACT
        for component in tariff.components
        if component.kind is ComponentKind.ENERGY
    ]
    if all(component.price is None for _, component in stated):
        return set()
    return {_with_vat(point, tariff, component) for tariff, component in stated}


def _with_vat(point: ChargingPoint, tariff: RawTariff, component: PriceComponent) -> Decimal | None:
    if component.price is None:
        return None
    unlabelled = reading_of_unlabelled(point.source, point.sub_source, point.party, point.operator)
    return including_vat(
        component.price, component.tax or tariff.tax, component.vat_percent, point.country, unlabelled
    )


def _e_clearing_issue(evse_id: str | None) -> str | None:
    """Why the price of a datex2_e_clearing_net point cannot be trusted."""
    normalised = None if evse_id is None else normalise_evse_id(evse_id)
    if normalised is None:
        return "without EVSE ID"
    if normalised.startswith(_SURCHARGED_E_CLEARING_PREFIXES):
        return "surcharged prefix"
    if normalised.startswith(_UNCHECKED_E_CLEARING_PREFIXES):
        return "unchecked prefix"
    return None


def _doubted_operator(point: ChargingPoint) -> str | None:
    normalised = point.matching_id or ""
    name = (point.operator or "").casefold()
    for doubted in _DOUBTED_PRICES:
        if doubted.current is not None and point.current not in (None, doubted.current):
            continue
        if normalised.startswith(doubted.prefixes) or name.startswith(doubted.names):
            return doubted.operator
    return None


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _party(raw: Any) -> str | None:
    text = _text(raw)
    if text is None:
        return None
    if "*" not in text and len(text) >= 5 and text[:2].isascii() and text[:2].isalpha():
        return f"{text[:2].upper()}*{text[2:].upper()}"
    return text


def _position(coordinates: Any) -> tuple[float, float]:
    try:
        latitude, longitude = float(coordinates["latitude"]), float(coordinates["longitude"])
    except (KeyError, TypeError, ValueError) as error:
        raise _Skip("point: unreadable position") from error
    if not (math.isfinite(latitude) and math.isfinite(longitude)):
        raise _Skip("point: unreadable position")
    return latitude, longitude


def _power_and_current(connectors: Iterable[Mapping[str, Any]]) -> tuple[float | None, Current | None]:
    options = [(_power(c), _current(c.get("power_type"))) for c in connectors]
    return max(options, key=lambda option: option[0] or 0, default=(None, None))


def _power(connector: Mapping[str, Any]) -> float | None:
    """In kW. OCPDB reports `max_electric_power` in watts."""
    volts, amperes = ocpi.number(connector.get("max_voltage")), ocpi.number(connector.get("max_amperage"))
    calculated = None
    if volts is not None and amperes is not None:
        phases = {"AC_2_PHASE": 2, "AC_2_PHASE_SPLIT": 2, "AC_3_PHASE": 3}.get(str(connector.get("power_type")), 1)
        factor = math.sqrt(phases) if phases == 3 and volts >= 380 else phases
        calculated = float(volts * amperes) * factor
    stated = ocpi.number(connector.get("max_electric_power"))
    for watts in (stated, calculated):
        if watts is not None and _PLAUSIBLE_KW[0] <= float(watts) / 1000 <= _PLAUSIBLE_KW[1]:
            return float(watts) / 1000
    return None


def _current(power_type: Any) -> Current | None:
    text = str(power_type)
    return Current.DC if text == "DC" else Current.AC if text.startswith("AC_") else None


def _tariffs_of(
    sub_source: str,
    evse_uid: str | None,
    by_tariff: Mapping[_Key, _Tariff],
    by_evse: Mapping[_Key, list[_Association]],
    problems: Counter[str],
) -> tuple[tuple[RawTariff, ...], datetime | None]:
    if evse_uid is None:
        return (), None
    associations = by_evse.get((sub_source, evse_uid), ())
    if not associations:
        return (), None
    found: dict[RawTariff, list[datetime]] = defaultdict(list)
    for association in associations:
        entry = by_tariff.get((sub_source, association.tariff_id))
        if entry is None:
            problems["tariff: ID not in the list"] += 1
            found[_UNKNOWN_TARIFF]
            continue
        tariff = replace(
            entry.tariff,
            use=association.use if association.use is not TariffUse.UNSTATED else entry.tariff.use,
            valid_from=_later(entry.tariff.valid_from, association.valid_from),
            valid_until=_earlier(entry.tariff.valid_until, association.valid_until),
        )
        times = [t for t in (entry.updated, association.updated) if t is not None]
        found[tariff].extend(times)
    for use in (TariffUse.AD_HOC, TariffUse.UNSTATED, TariffUse.REGULAR, TariffUse.OTHER):
        times = [t for tariff, stamp_list in found.items() if tariff.use is use for t in stamp_list]
        if times:
            return tuple(found), max(times)
    return tuple(found), None


def _later(first: datetime | None, second: datetime | None) -> datetime | None:
    if first is None:
        return second
    return first if second is None else max(first, second)


def _earlier(first: datetime | None, second: datetime | None) -> datetime | None:
    if first is None:
        return second
    return first if second is None else min(first, second)


def _associations(
    entries: Iterable[Any], enabled: set[str], problems: Counter[str]
) -> dict[_Key, list[_Association]]:
    result: dict[_Key, list[_Association]] = defaultdict(list)
    for raw in entries:
        if not isinstance(raw, dict):
            problems["tariff association: unreadable"] += 1
            continue
        source = _text(raw.get("source"))
        if source is None or source not in enabled:
            continue
        tariff_id = _text(str(raw["tariff_id"])) if raw.get("tariff_id") is not None else None
        if tariff_id is None:
            problems["tariff association: no tariff ID"] += 1
            continue
        try:
            association = _Association(
                tariff_id=tariff_id,
                use=ocpi.tariff_use(_text(raw.get("audience"))),
                valid_from=_limit(raw.get("start_date_time")),
                valid_until=_limit(raw.get("end_date_time")),
                updated=_moment(raw.get("last_updated")),
            )
        except ValueError:
            problems["tariff association: unreadable"] += 1
            continue
        for evse in raw.get("evses") or []:
            if not isinstance(evse, dict) or raw.get("evses") is None:
                continue
            uid = _text(str(evse["evse_uid"])) if evse.get("evse_uid") is not None else None
            if uid is not None:
                result[(source, uid)].append(association)
    return result


def _tariffs(entries: Iterable[Any], enabled: set[str], problems: Counter[str]) -> dict[_Key, _Tariff]:
    result: dict[_Key, _Tariff] = {}
    for raw in entries:
        if not isinstance(raw, dict):
            problems["tariff: unreadable"] += 1
            continue
        source = _text(raw.get("source"))
        if source is None or source not in enabled:
            continue
        tariff_id = _text(str(raw["id"])) if raw.get("id") is not None else None
        if tariff_id is None:
            problems["tariff: no ID"] += 1
            continue
        key = (source, tariff_id)
        try:
            result[key] = _tariff(raw)
        except (AttributeError, KeyError, TypeError, ValueError):
            problems["tariff: unreadable"] += 1
            result[key] = _Tariff(_UNKNOWN_TARIFF, None)
    return result


def _tariff(raw: Mapping[str, Any]) -> _Tariff:
    elements = [e for e in raw["elements"] if not ocpi.is_reservation(ocpi.restrictions_of(e))]
    components: list[PriceComponent] = []
    unsupported: set[str] = set()
    for element in elements:
        conditions = ocpi.conditions(ocpi.restrictions_of(element))
        for price in element["price_components"]:
            if not isinstance(price, dict):
                raise TypeError("price component is not an object")
            tax, vat_percent, tax_issue = _tax_and_vat(raw, price)
            if tax_issue is not None:
                unsupported.add(tax_issue)
            if _is_ignorable_typeless(element, price):
                continue
            kind_issue = _kind_issue(price)
            if kind_issue is not None:
                unsupported.add(kind_issue)
                continue
            kind = ocpi.KINDS[price["type"]]
            component = ocpi.component(kind, price, conditions, read_step=ocpi.step_if_readable, tax=tax)
            components.append(replace(component, vat_percent=vat_percent))
    minimum = raw.get("min_price")
    if minimum is not None:
        amounts = {
            "excl_vat": minimum.get("before_taxes", minimum.get("excl_vat")),
            "incl_vat": minimum.get("after_taxes", minimum.get("incl_vat")),
        }
        components.append(ocpi.minimum_price(amounts, gross_must_exceed_net=False))
    tariff = RawTariff(
        currency=str(raw.get("currency") or ""),
        components=tuple(components),
        use=ocpi.tariff_use(raw.get("type")),
        valid_from=_limit(raw.get("start_date_time")),
        valid_until=_limit(raw.get("end_date_time")),
        unsupported=frozenset(unsupported),
    )
    return _Tariff(tariff, _moment(raw.get("last_updated")))


def _tax_and_vat(tariff: Mapping[str, Any], price: Mapping[str, Any]) -> tuple[Tax, Decimal | None, str | None]:
    """Reads OCPI 3.0 component-level `tax_included` and `taxes`, falling back to tariff-level `tax_included`."""
    vat_rates: set[Decimal] = set()
    for tax_entry in price.get("taxes") or []:
        if not isinstance(tax_entry, dict):
            return Tax.UNSTATED, None, "unreadable tax entry"
        if str(tax_entry.get("name") or "").upper() == "VAT":
            rate = ocpi.number(tax_entry.get("percentage"))
            if rate is None:
                return Tax.UNSTATED, None, "unreadable VAT rate"
            vat_rates.add(rate)
    if len(vat_rates) > 1:
        return Tax.UNSTATED, None, "multiple VAT rates"
    vat_percent = vat_rates.pop() if vat_rates else None

    comp_included = price.get("tax_included")
    if isinstance(comp_included, bool):
        return (Tax.GROSS if comp_included else Tax.NET), vat_percent, None
    tariff_included = tariff.get("tax_included")
    if tariff_included == "YES":
        return Tax.GROSS, vat_percent, None
    if tariff_included == "NO":
        return Tax.NET, vat_percent, None
    if tariff_included == "N/A" and not vat_percent:
        return Tax.GROSS, vat_percent, None
    return Tax.UNSTATED, vat_percent, None


def _is_ignorable_typeless(element: Mapping[str, Any], price: Mapping[str, Any]) -> bool:
    """Whether a component without a type is an unrestricted zero placeholder with no step size."""
    return (
        price.get("type") is None
        and not ocpi.restrictions_of(element)
        and set(price) <= {"type", "price", "tax_included", "taxes"}
        and ocpi.number(price.get("price")) == 0
    )


def _kind_issue(price: Mapping[str, Any]) -> str | None:
    if "type" not in price or price.get("type") is None:
        return "missing component type"
    if price["type"] not in ocpi.KINDS:
        return str(price["type"])
    if price["type"] == "ENERGY" and ocpi.is_large_energy_step(ocpi.number(price.get("step_size"))):
        return "step_size of ENERGY"
    return None


def _limit(text: Any) -> datetime | None:
    moment = ocpi.moment(text, naive_is_utc=True)
    if text and moment is None:
        raise ValueError(f"Unreadable validity: {text}")
    return moment


def _moment(text: Any) -> datetime | None:
    return ocpi.changed(text, naive_is_utc=True)
