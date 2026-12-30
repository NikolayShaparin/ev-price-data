"""Germany: selected providers from the `jeroentrappers/charging` NDJSON export.

`FEEDS` lists the providers and what each is for: a backup for OCPDB, or only for looking up which of several tariffs
in OCPDB applies to a point (`germany.with_assigned_tariffs`). The export reads the feeds of the providers itself, so it
also has them while OCPDB cannot be reached. Its format and its known limits are described in `belgium.py`. The rules of
`germany.py` for prices apply here too, except to the points that are only for looking up: they are kept as read,
because the rules apply to the points of OCPDB for which they are looked up.

The export leaves out some terms of the fees that OCPDB states. The price of a point is therefore unknown if its tariff
has a paid fee per minute from the start of the session. It is usually the earliest of several fees that contradict
each other or rise later, and the others are missing.

The downloaded files have to match the sizes and checksums in the manifest, and the export must not be older than
`MAX_AGE`.
"""

import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..download import download
from ..model import ChargingPoint, ComponentKind
from . import belgium, germany
from .belgium import INDEX_URL, NDJSON_URL

SOURCE = "charging_export_de"
MAX_AGE = timedelta(days=3)
"""Of the export. Without a limit, the prices of one that is no longer made would count as new forever."""


@dataclass(frozen=True, kw_only=True)
class Feed:
    """A provider of the export that may be used, with its offer on Mobilithek.

    Raises ValueError if something is not stated, or if the offer requires an approval. The licence of the export does
    not replace that of the provider, and what the public offer does not settle is not used.
    """

    publisher: str
    offer: str
    """ID of the offer, which is at `https://mobilithek.info/offers/<ID>`."""
    licence: str
    """That of the offer, by its SPDX name."""
    approval_required: bool | None
    """`providerApprovalRequired` of the offer. None if it was not read."""
    approval_required_for_anonymous_access: bool | None
    """`providerApprovalAnonymousAccessRequired` of the offer. None if it was not read."""
    checked: date
    """When the offer was read."""
    confirmed_by: tuple[str, ...]
    """Whose prices equal those of the feed: operators by what they publish, or the same feed in OCPDB."""
    lookup_only: bool = False
    """Its points are never published."""

    def __post_init__(self) -> None:
        for name in ("publisher", "offer", "licence", "checked", "confirmed_by"):
            if not getattr(self, name):
                raise ValueError(f"Feed without {name}: {self}")
        # Neither True nor None will do.
        if self.approval_required is not False or self.approval_required_for_anonymous_access is not False:
            raise ValueError(f"Feed that may need an approval: {self}")


FEEDS: dict[str, Feed] = {
    "mob-enbwag": Feed(
        publisher="EnBW AG",
        offer="907574882292453376",
        licence="CC-BY-4.0",
        approval_required=False,
        approval_required_for_anonymous_access=False,
        checked=date(2026, 12, 30),
        confirmed_by=("datex2_enbw in OCPDB",),
    ),
    "mob-echs": Feed(
        publisher="smartlab Innovationsgesellschaft mbH",
        offer="996825300704600064",
        licence="CC0-1.0",
        approval_required=False,
        approval_required_for_anonymous_access=False,
        checked=date(2026, 12, 30),
        confirmed_by=("ESWE Versorgung", "Stadtwerke Konstanz", "SWM", "Stadtwerke Duisburg"),
        lookup_only=True,
    ),
}
"""By `cpo_id` of the export, the preferred one first.

Left out on purpose: `mob-chargecloudgmbh` and `mob-desma` (SMATRICS), whose offers require an approval for anonymous
access. OCPDB has both, published by an official body."""

ALLOWED_CPOS: tuple[str, ...] = tuple(FEEDS)
LOOKUP_CPOS: frozenset[str] = frozenset(cpo for cpo, feed in FEEDS.items() if feed.lookup_only)

_PER_MINUTE = (ComponentKind.MINUTE, ComponentKind.CHARGING, ComponentKind.IDLE)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_LOG = logging.getLogger(f"ev_price_data.{SOURCE}")


class _Mismatch(ValueError):
    """A file does not match the manifest, as it can if the export is made anew during the download."""


def download_files(directory: Path, now: datetime | None = None) -> tuple[Path, list[Path]]:
    """Downloads the export manifest and all `DE-*` NDJSON files sequentially.

    If a file does not match the manifest, all of them are downloaded once more. Raises ValueError if they still
    do not match, if the manifest does not state the size and checksum of each, or if the export is older than
    `MAX_AGE` at `now`, which defaults to the current time.
    """
    now = now or datetime.now(UTC)
    try:
        return _download_export(directory, now)
    except _Mismatch as mismatch:
        _LOG.warning("%s, downloading the export once more", mismatch)
        return _download_export(directory, now)


def _download_export(directory: Path, now: datetime) -> tuple[Path, list[Path]]:
    index_path = directory / "index.json"
    download(INDEX_URL, index_path)
    manifest = belgium._read_json(index_path)
    regions = sorted(r for r in manifest.get("regions", []) if isinstance(r, str) and r.startswith("DE-"))
    if not regions:
        raise ValueError("No DE-* regions listed in charging export index.json")
    generated = data_time(index_path)
    if now - generated > MAX_AGE:
        raise ValueError(f"The charging export is older than {MAX_AGE.days} days: generated at {generated}")
    expected = [_size_and_checksum(manifest, f"ndjson/{region}.ndjson") for region in regions]
    paths: list[Path] = []
    for region in regions:
        target = directory / f"{region}.ndjson"
        download(NDJSON_URL.format(region=region), target)
        paths.append(target)
    for path, (size, checksum) in zip(paths, expected):
        with path.open("rb") as file:
            actual = hashlib.file_digest(file, "sha256").hexdigest()
        if path.stat().st_size != size or actual != checksum:
            raise _Mismatch(f"{path.name} does not match the size and checksum in index.json")
    return index_path, paths


def _size_and_checksum(manifest: Mapping[str, Any], name: str) -> tuple[int, str]:
    files = manifest.get("files")
    entry = files.get(name) if isinstance(files, dict) else None
    if isinstance(entry, dict):
        size, checksum = entry.get("bytes"), entry.get("sha256")
        if type(size) is int and isinstance(checksum, str) and _SHA256.fullmatch(checksum):
            return size, checksum
    raise ValueError(f"No readable size and checksum of {name} in index.json")


def data_time(index_path: Path) -> datetime:
    """The `generated_at` timestamp of the export manifest."""
    return belgium.data_time(index_path)


def read_points(paths: Sequence[Path], problems: Counter[str]) -> Iterator[ChargingPoint]:
    """All usable German charging points from allowed CPOs.

    A point has the greatest power of its connectors and all their differing tariffs, so that tariffs
    which contradict each other leave the price unknown. Points of different providers stay apart, also those
    with the same EVSE ID.
    """
    points: dict[object, ChargingPoint] = {}
    for path in paths:
        with path.open("rb") as file:
            for line in file:
                try:
                    text = line.decode("utf-8").strip()
                    if not text:
                        continue
                    point = _point(json.loads(text, parse_float=Decimal), problems)
                except belgium._Skip as reason:
                    problems[str(reason)] += 1
                    continue
                except (AttributeError, TypeError, ValueError, RecursionError):
                    problems["point: unreadable"] += 1
                    continue
                evse_id = point.matching_id
                key = len(points) if evse_id is None else (point.sub_source, evse_id)
                known = points.get(key)
                points[key] = point if known is None else belgium._joined(known, point)
    yield from with_current_rules(points.values(), problems)


def with_current_rules(points: Iterable[ChargingPoint], problems: Counter[str]) -> Iterator[ChargingPoint]:
    """Points as the rules for positions and prices leave them today, also those of an earlier run.

    Points that already follow the rules stay the same, and so do those that are only for looking up.
    """
    for point in points:
        if point.sub_source in LOOKUP_CPOS:
            yield point
            continue
        for ruled in germany.with_current_rules((point,), problems):
            if _has_uncertain_fee(ruled):
                problems["point: fee that the export may state incompletely"] += 1
                ruled = replace(ruled, tariffs=(belgium._UNKNOWN_TARIFF,))
            yield ruled


def _has_uncertain_fee(point: ChargingPoint) -> bool:
    return any(
        c.kind in _PER_MINUTE and c.price and c.conditions.from_minute == 0
        for t in point.tariffs
        for c in t.components
    )


def _point(raw: Any, problems: Counter[str]) -> ChargingPoint:
    """The point without the rules for its position and price."""
    if not isinstance(raw, dict):
        raise belgium._Skip("point: unreadable")
    cpo = belgium._text(raw.get("cpo_id"))
    if cpo not in ALLOWED_CPOS:
        raise belgium._Skip("point: provider not enabled")
    if raw.get("private") is True:
        raise belgium._Skip("point: private")
    latitude, longitude = belgium._position(raw.get("lat"), raw.get("lon"))
    evse_id = belgium._text(raw.get("evse_uid"))
    operator, site_name = belgium._operator_and_name(raw)
    return ChargingPoint(
        source=SOURCE,
        sub_source=cpo,
        country="DE",
        time_zone="Europe/Berlin",
        latitude=latitude,
        longitude=longitude,
        point_id=evse_id,
        evse_id=evse_id,
        operator=operator,
        party=belgium._party(evse_id),
        site_name=site_name,
        power_kw=belgium._power(raw.get("power_kw")),
        current=belgium._current(raw.get("current_type")),
        updated=None,
        tariffs=belgium._tariffs(raw.get("tariff"), problems),
    )
