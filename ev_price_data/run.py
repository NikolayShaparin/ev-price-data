"""Complete daily pipeline run for the ODbL dataset and the separate Swiss SFOE dataset.

Follows the 11 steps documented in README.md: each source is read, filtered, counted and checked
against its history independently; then all chosen points are filtered for Tesla again, deduplicated
in source preference order, built into sites, cleaned of covered register entries, written and
validated before publication.

The published state of the previous run is what keeps a failing source in the dataset. If it cannot
be read for another reason than that it does not exist, the run fails and the published version stays.
It is read before the sources, so that such a run ends early. The Swiss dataset is separate: if it
cannot be built or does not pass its checks, only it is left out.

The sources of a dataset are read at the same time, and their results are processed in their order.
A kept source is not read: its last good result is used. So the daily workflow can publish all other
countries first, and Germany, which takes hours, in a second run. A source without a usable history
is read after all if something of it is published, as keeping it would lose that.

A source can consist of parts, each with a last good result of its own. If only some parts can be
read, those are used, and the others are treated like a source that failed. Such a source is kept
or read as a whole. A part can be only for looking up: it has a history like the others, but its
points are never published. They decide which tariff applies where another source lists several.
Histories keep the points as read, so that decision is made anew in each run.

A source can have a patient way of reading, which waits longer for a busy server, but not once all
other sources of its dataset are read.

A source that asks the same server as an earlier one is read after that one, never at the same time,
and after a pause if reading that one failed in a download. The earlier one's patience does not depend
on it. A source that starts when all others are read is not read patiently.
"""

import argparse
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

from . import history, progress
from .checks import PriceLimits, Report, check_dataset
from .dataset import CHANGES, ODBL, Licence, SourceInfo, write_dataset
from .download import DownloadError, download
from .duplicates import without_covered_register_entries, without_duplicates
from .exchange_rates import download_rates, read_date, read_rates
from .history import Counts, History, HistoryError, Reason, Result
from .model import ChargingPoint
from .prices import MAX_EUR_PER_FEE, MAX_EUR_PER_KWH, MIN_EUR_PER_KWH, price_of
from .sites import build_sites
from .sources import (
    belgium,
    bnetza,
    czechia,
    finland,
    france,
    germany,
    germany_export,
    italy,
    netherlands,
    openstreetmap,
    switzerland,
    tii,
    vialietuva,
)
from .tesla import without_tesla

CC_BY_4 = Licence("CC-BY-4.0", "https://creativecommons.org/licenses/by/4.0/")
CC0_1 = Licence("CC0-1.0", "https://creativecommons.org/publicdomain/zero/1.0/")
LO_2 = Licence("LO-2.0", "https://github.com/etalab/licence-ouverte/blob/master/LO.md")
SFOE_LICENCE = Licence(
    "Open use (source required; commercial use requires permission)",
    "https://github.com/SFOE/ichtankestrom_Documentation/blob/main/How%20to%20access%20the%20data.md",
)
_MOBIDATA_PAGE = "https://mobidata-bw.de/dataset/e-ladesaulen"
_DE_EXPORT_PAGE = "https://charging.appmire.be"
_OSM_PAGE = "https://www.openstreetmap.org/copyright"


RATES_FILE = "history/eurofxref-daily.xml"
"""The exchange rates of a run, published for the next one."""
MAX_RATES_AGE = timedelta(days=30)
# Not __name__, which is "__main__" when the module is run.
_LOG = logging.getLogger("ev_price_data.run")


def _source_log(name: str) -> logging.Logger:
    return logging.getLogger(f"ev_price_data.{name}")


@contextmanager
def _stage(name: str) -> Iterator[None]:
    """Logs the start and the duration of a part of the run."""
    _LOG.info("%s: started", name, extra={"stage": name})
    started = time.monotonic()
    try:
        yield
    finally:
        seconds = time.monotonic() - started
        _LOG.info("%s: ended after %.1f s", name, seconds, extra={"stage": name, "seconds": seconds})


class PreviousStateError(Exception):
    """The published state cannot be read, and going on could lose a part of it."""


class _OptionalStateError(Exception):
    """The same for the separate dataset, which is left out then."""


@dataclass(frozen=True)
class SourceDescription:
    """Static attribution metadata for one published source key (without `updated`)."""

    name: str
    credit: str
    licence: Licence
    changes: str = CHANGES
    url: str | None = None
    """Page of the source or its dataset."""


_MOBIDATA_CHANGES = (
    CHANGES + f" Obtained via MobiData BW OCPDB ({_MOBIDATA_PAGE}, dl-de/by-2-0,"
    " https://www.govdata.de/dl-de/by-2-0)."
)
_CORRECTED = " Some prices were corrected or completed from those that the operator publishes."
_FI_CHANGES = CHANGES + " Only tariffs that the source marks for ad-hoc payment are used."
_LISTED_CHANGES = CHANGES + " Only operators whose prices were compared with published ones have a price."
_BE_EXPORT_CHANGES = (
    CHANGES
    + " Derived from open EV charging data published via the Belgian National Access Point"
    " (transportdata.be) under AFIR Article 20, via the jeroentrappers/charging export (ODbL-1.0)."
)
_DE_EXPORT_CHANGES = (
    CHANGES + " Obtained via the jeroentrappers/charging export (https://charging.appmire.be, ODbL-1.0),"
    " which gets it from the German access point Mobilithek."
)
_ASSIGNED = (
    " Where several prices are listed for a charging point, the one that applies was chosen with the same provider's"
    " data (CC0-1.0) in the jeroentrappers/charging export (https://charging.appmire.be, ODbL-1.0,"
    " © the respective charge point operators), which gets it from the German access point Mobilithek."
    " A blocking fee can be missing."
)
_BNETZA_CHANGES = (
    "Converted to another format and combined with other sources. Prices are not included; Tesla sites and"
    f" entries near a charger of the same speed from another source were left out. Register: {bnetza.PAGE_URL}"
)
_OSM_CHANGES = (
    "Converted to another format and combined with other sources. Prices are not included;"
    " Tesla sites and entries near a priced charger of the same speed were left out."
)

SOURCE_DESCRIPTIONS: dict[str, SourceDescription] = {
    "qualicharge": SourceDescription(
        name="QualiCharge (France)",
        credit="DGEC / QualiCharge",
        licence=LO_2,
        changes=CHANGES + _CORRECTED,
        url="https://www.data.gouv.fr/datasets/infrastructures-de-recharge-pour-vehicules-electriques-donnees-ouvertes",
    ),
    "ndw": SourceDescription(
        name="NDW DOT-NL (Netherlands)",
        credit="NDW / DOT-NL",
        licence=CC0_1,
        url="https://docs.ndw.nu/algemeen/data-gebruiksvoorwaarden/",
    ),
    finland.SOURCE: SourceDescription(
        name="Fintraffic (Finland)",
        credit="Fintraffic / digitraffic.fi",
        licence=CC_BY_4,
        changes=_FI_CHANGES,
        url=finland.PAGE_URL,
    ),
    tii.SOURCE: SourceDescription(
        name="TII (Ireland)",
        credit="Transport Infrastructure Ireland (TII), data.gov.ie",
        licence=CC_BY_4,
        changes=_LISTED_CHANGES,
        url=tii.PAGE_URL,
    ),
    vialietuva.SOURCE: SourceDescription(
        name="Via Lietuva (Lithuania)",
        credit="AB Via Lietuva, ev.vialietuva.lt",
        licence=CC_BY_4,
        changes=_LISTED_CHANGES,
        url=vialietuva.PAGE_URL,
    ),
    "ocpdb/datex2_ecomovement": SourceDescription(
        name="Eco-Movement via OCPDB (Germany)",
        credit="Eco-Movement, MobiData BW",
        licence=CC_BY_4,
        changes=_MOBIDATA_CHANGES + _CORRECTED,
        url=_MOBIDATA_PAGE,
    ),
    "ocpdb/datex2_chargecloud": SourceDescription(
        name="chargecloud via OCPDB (Germany)",
        credit="chargecloud GmbH, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
        url=_MOBIDATA_PAGE,
    ),
    "ocpdb/datex2_enbw": SourceDescription(
        name="EnBW via OCPDB (Germany)",
        credit="EnBW AG, MobiData BW",
        licence=CC_BY_4,
        changes=_MOBIDATA_CHANGES,
        url=_MOBIDATA_PAGE,
    ),
    "ocpdb/datex2_smatrics": SourceDescription(
        name="SMATRICS via OCPDB (Germany)",
        credit="SMATRICS, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
        url=_MOBIDATA_PAGE,
    ),
    "ocpdb/datex2_ewe": SourceDescription(
        name="EWE via OCPDB (Germany)",
        credit="EWE, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
        url=_MOBIDATA_PAGE,
    ),
    "ocpdb/datex2_inergia": SourceDescription(
        name="INERGIA via OCPDB (Germany)",
        credit="INERGIA GmbH, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
        url=_MOBIDATA_PAGE,
    ),
    "ocpdb/datex2_taubert": SourceDescription(
        name="Taubert Consulting via OCPDB (Germany)",
        credit="Taubert Consulting GmbH, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
        url=_MOBIDATA_PAGE,
    ),
    "ocpdb/datex2_wirelane": SourceDescription(
        name="Wirelane via OCPDB (Germany)",
        credit="Wirelane GmbH, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
        url=_MOBIDATA_PAGE,
    ),
    "ocpdb/datex2_e_clearing_net": SourceDescription(
        name="e-clearing.net via OCPDB (Germany)",
        credit="smartlab / e-clearing.net, MobiData BW, jeroentrappers/charging",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES + _ASSIGNED,
        url=_MOBIDATA_PAGE,
    ),
    "charging_export_de/mob-enbwag": SourceDescription(
        name="EnBW via charging export (Germany)",
        credit="EnBW AG, Mobilithek, jeroentrappers/charging",
        licence=CC_BY_4,
        changes=_DE_EXPORT_CHANGES,
        url=_DE_EXPORT_PAGE,
    ),
    "charging_export/ecomovement": SourceDescription(
        name="Eco-Movement via charging export (Belgium)",
        credit="Eco-Movement, transportdata.be, jeroentrappers/charging",
        licence=CC_BY_4,
        changes=_BE_EXPORT_CHANGES,
        url="https://transportdata.be/dataset/public-charging-infrastructure-static-dataset-selected-cpos-datex-ii",
    ),
    "charging_export/monta": SourceDescription(
        name="Monta via charging export (Belgium)",
        credit="Monta, transportdata.be, jeroentrappers/charging",
        licence=CC_BY_4,
        changes=_BE_EXPORT_CHANGES,
        url="https://transportdata.be/dataset/public_charging_infrastructure_monta",
    ),
    "charging_export/indigo": SourceDescription(
        name="Group INDIGO via charging export (Belgium)",
        credit="Group INDIGO, transportdata.be, jeroentrappers/charging",
        licence=ODBL,
        changes=_BE_EXPORT_CHANGES,
        url="https://transportdata.be/dataset/indigo-open-data-evcharging",
    ),
    "bnetza": SourceDescription(
        name="Bundesnetzagentur charging register (Germany)",
        credit="Bundesnetzagentur.de",
        licence=CC_BY_4,
        changes=_BNETZA_CHANGES,
        url=bnetza.PAGE_URL,
    ),
    "osm": SourceDescription(
        name="OpenStreetMap (Italy, San Marino, Vatican City)",
        credit="© OpenStreetMap contributors",
        licence=ODBL,
        changes=_OSM_CHANGES,
        url=_OSM_PAGE,
    ),
    "osm_cz": SourceDescription(
        name="OpenStreetMap (Czechia)",
        credit="© OpenStreetMap contributors",
        licence=ODBL,
        changes=_OSM_CHANGES,
        url=_OSM_PAGE,
    ),
    "sfoe": SourceDescription(
        name="SFOE ich tanke strom (Switzerland, Liechtenstein)",
        credit="Swiss Federal Office of Energy (SFOE), Ladestationen für Elektroautos (ich-tanke-strom.ch)",
        licence=SFOE_LICENCE,
        changes=(
            "Converted to another format. Prices were converted to include VAT;"
            " unclear prices, duplicates and Tesla sites were left out."
        ),
        url="https://opendata.swiss/de/dataset/ladestationen-fuer-elektroautos",
    ),
}
"""Every source key that may be published, with its required credit and licence."""


type _Read = tuple[list[ChargingPoint] | Mapping[str, list[ChargingPoint] | Exception], datetime]
"""The points and the time of their data. If the source has parts, the points of each part, or why it was not read."""


@dataclass(frozen=True)
class SourceAdapter:
    """One runnable source in the pipeline."""

    name: str
    fetch: Callable[[Path, Counter[str], datetime], _Read]
    is_register: bool = False
    """Entries without a price from register sources are dropped within 100 m of a priced charger of the same speed."""
    covered_by_unpriced: bool = False
    """For a register: its entries are also dropped near a charger of another source that has no price."""
    sub_sources: frozenset[str] | None = None
    """Those that may be published, None if the source has no parts."""
    current_rules: Callable[[Iterable[ChargingPoint], Counter[str]], Iterable[ChargingPoint]] | None = None
    """Applies the source's own rules, as they are today, to points of an earlier run. Must be idempotent."""
    warn_about: str | None = None
    """Problems that contain this text are shown as a warning."""
    fetch_patiently: Callable[[Path, Counter[str], datetime, threading.Event], _Read] | None = None
    """Like `fetch`, but waits longer for a busy server, until the event is set."""
    parts: tuple[str, ...] = ()
    """Sub-sources with a last good result of their own each, the preferred one first. No others are published."""
    lookup_parts: frozenset[str] = frozenset()
    """Those of `parts` that are never published, only used to choose between the tariffs of another source."""
    after: str | None = None
    """A source that comes before this one and asks the same server. If it is read, this one is read after it."""

    def units(self) -> tuple["SourceAdapter", ...]:
        """What has a history of its own: each part, under the name `source/part`, or else the source."""
        if not self.parts:
            return (self,)
        return tuple(
            replace(
                self,
                name=f"{self.name}/{part}",
                sub_sources=frozenset({part}),
                parts=(),
                lookup_parts=self.lookup_parts & {part},
            )
            for part in self.parts
        )


def _fetch_france(directory: Path, problems: Counter[str], now: datetime) -> tuple[list[ChargingPoint], datetime]:
    points_file, tariffs_file = france.download_files(directory)
    points = list(france.read_points(points_file, tariffs_file, problems))
    return points, france.data_time(points_file, tariffs_file, now)


def _fetch_netherlands(directory: Path, problems: Counter[str], now: datetime) -> tuple[list[ChargingPoint], datetime]:
    locations_file, tariffs_file = netherlands.download_files(directory)
    return list(netherlands.read_points(locations_file, tariffs_file, problems)), now


def _fetch_finland(directory: Path, problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
    locations_file, tariffs_file = finland.download_files(directory)
    points = list(finland.read_points(locations_file, tariffs_file, problems))
    return points, finland.data_time(locations_file, tariffs_file)


def _fetch_ireland(directory: Path, problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
    locations_file, tariffs_file = tii.download_files(directory)
    points = list(tii.read_points(locations_file, tariffs_file, problems))
    return points, tii.data_time(locations_file, tariffs_file)


def _fetch_lithuania(directory: Path, problems: Counter[str], now: datetime) -> tuple[list[ChargingPoint], datetime]:
    location_pages, tariffs_file = vialietuva.download_files(directory)
    points = list(vialietuva.read_points(location_pages, tariffs_file, problems))
    return points, vialietuva.data_time(location_pages, tariffs_file, now)


def _fetch_germany(directory: Path, problems: Counter[str], now: datetime) -> _Read:
    tariffs_pages, association_pages, location_pages = germany.download_files(directory)
    parts: dict[str, list[ChargingPoint] | Exception] = {}
    for part, pages in location_pages.items():
        try:
            if isinstance(pages, Exception):
                raise pages
            parts[part] = list(germany.read_points(tariffs_pages, association_pages, {part: pages}, problems))
        except Exception as error:  # One part failing must never affect another one.
            parts[part] = error
    return parts, now


def _fetch_belgium(directory: Path, problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
    index_path, ndjson_paths = belgium.download_files(directory)
    return list(belgium.read_points(ndjson_paths, problems)), belgium.data_time(index_path)


def _fetch_germany_export(directory: Path, problems: Counter[str], _now: datetime) -> _Read:
    index_path, ndjson_paths = germany_export.download_files(directory)
    # A provider that is missing in the export has no points, so its last good result is used.
    parts: dict[str, list[ChargingPoint]] = {cpo: [] for cpo in germany_export.ALLOWED_CPOS}
    for point in germany_export.read_points(ndjson_paths, problems):
        parts[point.sub_source or ""].append(point)
    return parts, germany_export.data_time(index_path)


def _fetch_bnetza(directory: Path, problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
    register_file = bnetza.download_files(directory)
    return list(bnetza.read_points(register_file, problems)), bnetza.data_time(register_file)


def _fetch_italy(
    directory: Path, problems: Counter[str], _now: datetime, others_done: threading.Event | None = None
) -> tuple[list[ChargingPoint], datetime]:
    data_files = italy.download_files(directory, others_done)
    return list(italy.read_points(data_files, problems)), italy.data_time(data_files)


def _fetch_czechia(
    directory: Path, problems: Counter[str], _now: datetime, others_done: threading.Event | None = None
) -> tuple[list[ChargingPoint], datetime]:
    data_files = czechia.download_files(directory, others_done)
    return list(czechia.read_points(data_files, problems)), czechia.data_time(data_files)


def _fetch_switzerland(directory: Path, problems: Counter[str], now: datetime) -> tuple[list[ChargingPoint], datetime]:
    location_pages, tariff_pages = switzerland.download_files(directory)
    return list(switzerland.read_points(location_pages, tariff_pages, problems)), now


# Ordered by preference: direct official sources come before the third-party exports and the registers.
MAIN_ADAPTERS: tuple[SourceAdapter, ...] = (
    SourceAdapter("qualicharge", _fetch_france, current_rules=france.with_current_rules),
    SourceAdapter("ndw", _fetch_netherlands),
    SourceAdapter(finland.SOURCE, _fetch_finland),
    SourceAdapter(tii.SOURCE, _fetch_ireland),
    SourceAdapter(vialietuva.SOURCE, _fetch_lithuania),
    SourceAdapter(
        "ocpdb",
        _fetch_germany,
        current_rules=germany.with_current_rules,
        warn_about=germany.DIFFERS_FROM_CONFIRMED,
        parts=germany.ENABLED_SUB_SOURCES,
    ),
    # Stands in for one provider of OCPDB, and tells which tariff applies at the points of another one.
    SourceAdapter(
        "charging_export_de",
        _fetch_germany_export,
        current_rules=germany_export.with_current_rules,
        parts=germany_export.ALLOWED_CPOS,
        lookup_parts=germany_export.LOOKUP_CPOS,
    ),
    SourceAdapter("charging_export", _fetch_belgium, sub_sources=belgium.ALLOWED_CPOS),
    SourceAdapter("osm", _fetch_italy, is_register=True, fetch_patiently=_fetch_italy),
    SourceAdapter("osm_cz", _fetch_czechia, is_register=True, fetch_patiently=_fetch_czechia, after="osm"),
    # Shows every German location that no other source has, so also the chargers without any price.
    SourceAdapter("bnetza", _fetch_bnetza, is_register=True, covered_by_unpriced=True),
)
SFOE_ADAPTER = SourceAdapter("sfoe", _fetch_switzerland)


@dataclass(frozen=True)
class RunSummary:
    report: Report
    sfoe_report: Report | None
    accepted_loss: int
    sfoe_accepted_loss: int
    source_reasons: dict[str, str]
    """By source, or by `source/part` if the source has parts."""
    source_warnings: list[str]
    """About sources that are missing, reused or expired, prices to check again, and old exchange rates."""
    missing_sources: list[str] = field(default_factory=list)
    """Sources of the main dataset, or their parts, without any result, also of parts that are only for looking up."""


@dataclass
class _PreviousState:
    """What the previous run published of one dataset. A part of a source counts as a source."""

    index: Mapping[str, Any] | None = None
    index_error: PreviousStateError | None = None
    histories: dict[str, History] = field(default_factory=dict)
    """By source, as the rules of today leave them."""
    unusable: dict[str, str] = field(default_factory=dict)
    """By source, what is wrong with a history that exists."""
    errors: dict[str, PreviousStateError] = field(default_factory=dict)
    """By source, why its history cannot be downloaded."""


@dataclass
class _Fetched:
    """What reading one source gave."""

    problems: Counter[str] = field(default_factory=Counter)
    results: dict[str, Result] = field(default_factory=dict)
    """By source, or by `source/part` if the source has parts."""
    failures: dict[str, str] = field(default_factory=dict)
    """In the same way, why there is no result."""
    download_error: DownloadError | None = None
    """Set if reading failed because of a download."""


@dataclass(frozen=True)
class _Built:
    """What `_build_dataset` wrote, as far as the checks need it."""

    accepted_loss: int
    expired: bool
    """A source was too old, so its prices were left out."""
    missing: list[str]
    """Sources, or their parts, without any result to publish."""


def run_pipeline(
    output: Path,
    work_dir: Path,
    *,
    now: datetime | None = None,
    units_per_euro: Mapping[str, Decimal] | None = None,
    main_adapters: Sequence[SourceAdapter] = MAIN_ADAPTERS,
    sfoe_adapter: SourceAdapter | None = SFOE_ADAPTER,
    descriptions: Mapping[str, SourceDescription] = SOURCE_DESCRIPTIONS,
    previous_dir: Path | None = None,
    previous_url: str | None = None,
    accept_drop: Collection[str] = (),
    keep: Collection[str] = (),
    patient: Collection[str] = (),
    sleep: Callable[[float], None] = time.sleep,
) -> RunSummary:
    """Runs the complete daily build into `output` (which must be empty or not exist yet).

    The sources named in `keep` are not read, their last good result is used. One of which the
    published state lists something, but has no usable history, is read all the same. Those named in
    `patient` are read patiently, if they are read and have such a way.
    """
    run_time = now or datetime.now(UTC)
    if run_time.tzinfo is None:
        raise ValueError(f"Time without time zone: {run_time}")
    warnings: list[str] = []
    rates_file: Path | None = None
    if units_per_euro is None:
        units_per_euro, rates_file = _exchange_rates(work_dir, previous_dir, previous_url, run_time, warnings)
    limits = PriceLimits(MIN_EUR_PER_KWH, MAX_EUR_PER_KWH, MAX_EUR_PER_FEE, units_per_euro)

    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise FileExistsError(f"Not empty: {output}")

    def load_state(adapters: Sequence[SourceAdapter], part: str, optional: bool) -> _PreviousState:
        """Before any source is read, because reading them takes hours."""
        return _load_previous_state(
            adapters=adapters,
            descriptions=descriptions,
            limits=limits,
            previous_dir=previous_dir / part if previous_dir is not None else None,
            previous_url=f"{previous_url.rstrip('/')}/{part}".rstrip("/") if previous_url else None,
            cache_dir=work_dir / "previous" / part,
            optional=optional,
            accept_drop=accept_drop,
            warnings=warnings,
        )

    with _stage("previous state"):
        main_state = load_state(main_adapters, "", False)
    sfoe_state: _PreviousState | None = None
    sfoe_failure: Exception | None = None
    if sfoe_adapter is not None:
        try:
            with _stage("sfoe: previous state"):
                sfoe_state = load_state((sfoe_adapter,), "sfoe", True)
        except Exception as error:  # The separate dataset must never block the main one.
            sfoe_failure = error

    # Before any source is read, and at once, so that the progress does not show a kept one as waiting.
    kept = _kept_sources(main_adapters, keep, main_state, descriptions)
    if sfoe_adapter is not None and sfoe_state is not None:
        kept |= _kept_sources((sfoe_adapter,), keep, sfoe_state, descriptions)

    source_reasons: dict[str, str] = {}
    main = _build_dataset(
        output=output,
        work_dir=work_dir,
        adapters=main_adapters,
        descriptions=descriptions,
        limits=limits,
        licence=ODBL,
        now=run_time,
        previous=main_state,
        optional=False,
        accept_drop=accept_drop,
        keep=kept,
        patient=patient,
        source_reasons=source_reasons,
        warnings=warnings,
        sleep=sleep,
    )
    if rates_file is not None:
        (output / RATES_FILE).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(rates_file, output / RATES_FILE)

    sfoe_report: Report | None = None
    sfoe_loss = 0
    sfoe_other_files: list[str] = []
    if sfoe_adapter is not None:
        sfoe_output = output / "sfoe"
        with _stage("sfoe"):
            try:
                if sfoe_state is None:
                    raise sfoe_failure or AssertionError("no state")
                sfoe = _build_dataset(
                    output=sfoe_output,
                    work_dir=work_dir,
                    adapters=(sfoe_adapter,),
                    descriptions=descriptions,
                    limits=limits,
                    licence=SFOE_LICENCE,
                    now=run_time,
                    previous=sfoe_state,
                    optional=True,
                    accept_drop=accept_drop,
                    keep=kept,
                    patient=patient,
                    source_reasons=source_reasons,
                    warnings=warnings,
                )
                sfoe_loss = sfoe.accepted_loss
                with _stage("sfoe: checks"):
                    sfoe_report = check_dataset(
                        sfoe_output,
                        limits,
                        sfoe_state.index,
                        accepted_loss=sfoe_loss,
                        other_files=_files_below(sfoe_output, "history"),
                        require_price=not sfoe.expired,
                    )
            except PreviousStateError:
                raise
            except Exception as error:  # The separate dataset must never block the main one.
                sfoe_report = Report(errors=[f"{type(error).__name__}: {error}"])
            if sfoe_report.errors:
                warnings.append("sfoe/: left out of this publication")
                shutil.rmtree(sfoe_output, ignore_errors=True)
                # The next run still needs the last good result.
                for name, saved_history in (sfoe_state.histories if sfoe_state is not None else {}).items():
                    history.save(sfoe_output / "history" / f"{name}.json.gz", saved_history)
            sfoe_other_files = [f"sfoe/{path}" for path in _files_below(sfoe_output)]

    with _stage("checks"):
        checked_main = check_dataset(
            output,
            limits,
            main_state.index,
            accepted_loss=main.accepted_loss,
            other_files=[*_files_below(output, "history"), *sfoe_other_files],
        )

    return RunSummary(
        report=checked_main,
        sfoe_report=sfoe_report,
        accepted_loss=main.accepted_loss,
        sfoe_accepted_loss=sfoe_loss,
        source_reasons=source_reasons,
        source_warnings=warnings,
        missing_sources=main.missing,
    )


def _files_below(directory: Path, part: str = "") -> list[str]:
    """The paths of all files in a part of the directory, relative to the directory."""
    return sorted(f.relative_to(directory).as_posix() for f in (directory / part).rglob("*") if f.is_file())


def _exchange_rates(
    work_dir: Path,
    previous_dir: Path | None,
    previous_url: str | None,
    now: datetime,
    warnings: list[str],
) -> tuple[Mapping[str, Decimal], Path]:
    """Today's rates, or else those published by an earlier run, if they are not too old.

    Rates only decide whether a price is plausible, so slightly old ones cannot make a price wrong.
    """
    directory = work_dir / "rates"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        path = download_rates(directory)
        return read_rates(path), path
    except (DownloadError, OSError, ValueError, ET.ParseError) as error:
        previous = _previous_file(previous_dir, previous_url, RATES_FILE, work_dir / "previous")
        if previous is None:
            raise
        day = read_date(previous)
        if now.date() - day > MAX_RATES_AGE:
            raise
        warnings.append(f"exchange rates of {day} used, today's cannot be loaded: {error}")
        return read_rates(previous), previous


def _publishable(adapter: SourceAdapter, descriptions: Mapping[str, SourceDescription]) -> Callable[[str, str], bool]:
    """Whether points of a source and part, which is empty if the source has none, may be published."""
    return lambda source, part: (
        (f"{source}/{part}" if part else source) in descriptions
        and (adapter.sub_sources is None or part in adapter.sub_sources)
        and part not in adapter.lookup_parts
    )


def _load_previous_state(
    *,
    adapters: Sequence[SourceAdapter],
    descriptions: Mapping[str, SourceDescription],
    limits: PriceLimits,
    previous_dir: Path | None,
    previous_url: str | None,
    cache_dir: Path,
    optional: bool,
    accept_drop: Collection[str],
    warnings: list[str],
) -> _PreviousState:
    """The published index and histories, each history as the rules of today leave it.

    With `optional`, state that cannot be downloaded is only noted, since nothing is lost if every
    source gives a new result, and a damaged index is ignored.
    """
    state = _PreviousState()
    try:
        state.index = _load_previous_index(previous_dir, previous_url, cache_dir)
    except PreviousStateError as error:
        # Only a failed download is worth another run, so an override does not help against it.
        if isinstance(error.__cause__, DownloadError):
            if not optional:
                raise
            state.index_error = error
        elif optional or "all" in accept_drop:
            warnings.append(f"previous index.json ignored: {error}")
        else:
            raise

    @cache
    def whole_history(source: str) -> History | HistoryError | None:
        """The one history of all parts of a source, as earlier versions saved it. Loaded only once."""
        path = _previous_file(previous_dir, previous_url, f"history/{source}.json.gz", cache_dir)
        try:
            return history.load(path) if path is not None else None
        except HistoryError as error:
            return error

    for adapter in (unit for source in adapters for unit in source.units()):
        source, _, part = adapter.name.partition("/")
        from_whole = False
        try:
            path = _previous_file(previous_dir, previous_url, f"history/{adapter.name}.json.gz", cache_dir)
            loaded = history.load(path) if path is not None else None
            # Only a missing file of a part is replaced, not a damaged one.
            if path is None and part:
                whole = whole_history(source)
                if isinstance(whole, HistoryError):
                    raise whole
                if whole is not None:
                    # A rejected series of the whole source says nothing about one part.
                    loaded, from_whole = replace(whole, drop=None), True
        except PreviousStateError as error:
            if not optional:
                raise
            state.errors[adapter.name] = error
            continue
        except HistoryError as error:
            state.unusable[adapter.name] = str(error)
            _source_log(adapter.name).info("previous history ignored: %s", error)
            continue
        if loaded is None:
            continue
        publishable = _publishable(adapter, descriptions)
        good = loaded.good
        points = tuple(
            p
            for p in good.points
            if publishable(p.source, p.sub_source or "") or (p.sub_source or "") in adapter.lookup_parts
        )
        # The history of the whole source also has the points of the other parts, which are left out here.
        if len(points) != len(good.points) and not from_whole:
            _source_log(adapter.name).info(
                "%d points of the history are no longer published", len(good.points) - len(points)
            )
        if adapter.current_rules is not None:
            problems: Counter[str] = Counter()
            points = tuple(adapter.current_rules(points, problems))
            for problem, count in sorted(problems.items()):
                _source_log(adapter.name).info("history, %s: %d", problem, count)
        # The new result follows the rules of today as well, so a stricter rule is no drop.
        if points != good.points:
            counts = _count_source(points, good.run_time, limits.units_per_euro)
            loaded = replace(loaded, good=replace(good, points=points, counts=counts))
        if points:
            state.histories[adapter.name] = loaded
    return state


def _kept_sources(
    adapters: Sequence[SourceAdapter],
    keep: Collection[str],
    previous: _PreviousState,
    descriptions: Mapping[str, SourceDescription],
) -> set[str]:
    """Those named in `keep` that can do without being read.

    That takes a history, or that nothing of the source is published. If the published state cannot
    be downloaded, the source is read, as only a new result can be published then. All parts of a
    source are read if one of them cannot do without.
    """
    kept: set[str] = set()
    for adapter in adapters:
        name = adapter.name
        if name not in keep:
            continue
        unusable = False
        for unit in adapter.units():
            listed = _listed_counts(previous.index, unit.name, _publishable(unit, descriptions))
            if previous.index_error or unit.name in previous.errors or (unit.name not in previous.histories and listed):
                unusable = True
                _source_log(unit.name).info("not kept, there is no usable history of what is published, so it is read")
        if not unusable:
            _source_log(name).info("not read, its last result is kept", extra={"state": "kept"})
            kept.add(name)
    return kept


def _fetch_source(
    adapter: SourceAdapter,
    directory: Path,
    now: datetime,
    units_per_euro: Mapping[str, Decimal],
    others_done: threading.Event | None,
    before: "Future[_Fetched] | None" = None,
    sleep: Callable[[float], None] = time.sleep,
) -> _Fetched:
    """Reads, filters and counts one source. Runs in a thread of its own.

    With `others_done`, it is read patiently, unless that is set already when reading starts. With
    `before`, reading starts once that has ended.
    """
    threading.current_thread().name = adapter.name
    log = _source_log(adapter.name)
    failed_before: DownloadError | None = None
    if before is not None:
        log.info("waiting until %s has been read", adapter.after)
        failed_before = before.result().download_error
    started = time.monotonic()
    fetched = _Fetched()
    data_time = now
    read: dict[str, Iterable[ChargingPoint] | Exception]
    try:
        if failed_before is not None:
            pause = openstreetmap.pause_after(failed_before)
            log.info("waiting %.0f s, as %s failed to download", pause, adapter.after)
            sleep(pause)
        log.info("reading started", extra={"state": "running"})
        started = time.monotonic()
        if others_done is None or others_done.is_set():
            raw, data_time = adapter.fetch(directory, fetched.problems, now)
        else:
            assert adapter.fetch_patiently is not None
            raw, data_time = adapter.fetch_patiently(directory, fetched.problems, now, others_done)
        read = {f"{adapter.name}/{part}": raw[part] for part in adapter.parts} if adapter.parts else {adapter.name: raw}
    except Exception as error:  # One source failing must never affect another source.
        read = {unit.name: error for unit in adapter.units()}
        if isinstance(error, DownloadError):
            fetched.download_error = error
    for name, points in read.items():
        try:
            if isinstance(points, Exception):
                raise points
            filtered = tuple(without_tesla(points, fetched.problems))
            fetched.results[name] = Result(filtered, data_time, now, _count_source(filtered, now, units_per_euro))
        except Exception as error:  # Nor must one part affect another part.
            fetched.failures[name] = f"{type(error).__name__}: {error}"

    seconds = time.monotonic() - started
    if not fetched.results:
        failure = "; ".join(dict.fromkeys(fetched.failures.values()))
        log.info("failed after %.1f s: %s", seconds, failure, extra={"state": "failed", "seconds": seconds})
        return fetched
    count = sum(len(result.points) for result in fetched.results.values())
    priced = sum(result.counts.priced_points for result in fetched.results.values())
    log.info(
        "%s in %.1f s: %d points, %d with a price",
        f"{len(fetched.results)} of {len(read)} parts read" if fetched.failures else "read",
        seconds,
        count,
        priced,
        extra={
            "state": "partial" if fetched.failures else "done",
            "seconds": seconds,
            "points": count,
            "priced": priced,
        },
    )
    return fetched


def _in_background[T](function: Callable[..., T], *args: Any) -> Future[T]:
    """Calls the function in a daemon thread, which a run that has failed does not wait for."""
    future: Future[T] = Future()

    def call() -> None:
        try:
            future.set_result(function(*args))
        except BaseException as error:  # Raised again by `result`.
            future.set_exception(error)

    threading.Thread(target=call, daemon=True).start()
    return future


def _set_when_done(event: threading.Event, futures: Sequence[Future[Any]]) -> None:
    """Sets the event as soon as all futures have ended, at once if there are none."""

    def ended(_: object) -> None:
        if all(future.done() for future in futures):
            event.set()

    if not futures:
        event.set()
    for future in futures:
        future.add_done_callback(ended)


def _build_dataset(
    *,
    output: Path,
    work_dir: Path,
    adapters: Sequence[SourceAdapter],
    descriptions: Mapping[str, SourceDescription],
    limits: PriceLimits,
    licence: Licence,
    now: datetime,
    previous: _PreviousState,
    optional: bool,
    accept_drop: Collection[str],
    keep: Collection[str],
    patient: Collection[str],
    source_reasons: dict[str, str],
    warnings: list[str],
    sleep: Callable[[float], None] = time.sleep,
) -> _Built:
    """Writes one dataset with its histories.

    A `PreviousStateError` ends the run. With `optional`, that is raised only if the state could not
    be downloaded and there is no new result; other problems with it affect only this dataset.
    """
    all_points: list[ChargingPoint] = []
    lookup_points: list[ChargingPoint] = []
    # Without prices, so they come after all others and hide no point of a less preferred source.
    expired_points: list[ChargingPoint] = []
    source_times: dict[str, datetime] = {}
    register_sources: set[str] = set()
    covered_by_unpriced: set[str] = set()
    histories_to_save: list[tuple[str, History]] = []
    accepted_loss = 0
    expired = False
    missing: list[str] = []

    # The separate dataset is the optional one, so its stages are named after it.
    prefix = "sfoe: " if optional else ""
    directories = [work_dir / adapter.name for adapter in adapters]
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    # Reading is mostly waiting for servers, so all sources are read at the same time. The results are
    # processed in the order of the adapters, so that the output does not depend on which ends first.
    others_done = {
        adapter.name: threading.Event()
        for adapter in adapters
        if adapter.name in patient and adapter.name not in keep and adapter.fetch_patiently is not None
    }
    # A source that waits for another one cannot be read before that one has ended.
    others = {
        name: [a.name for a in adapters if a.name not in (name, *keep) and a.after != name] for name in others_done
    }
    for name, event in others_done.items():
        if not others[name]:
            event.set()
    reading: dict[str, Future[_Fetched]] = {}
    turns: list[tuple[Future[_Fetched], Future[_Fetched]]] = []
    for adapter, directory in zip(adapters, directories):
        if adapter.name not in keep:
            before: Future[_Fetched] | None = None
            if adapter.after in reading:
                before = Future()
                turns.append((reading[adapter.after], before))
            reading[adapter.name] = _in_background(
                _fetch_source,
                adapter,
                directory,
                now,
                limits.units_per_euro,
                others_done.get(adapter.name),
                before,
                sleep,
            )
    for name, event in others_done.items():
        _set_when_done(event, [reading[other] for other in others[name]])
    # Registered last, so that a source has its turn only once the events show what has ended before it.
    for earlier, turn in turns:
        earlier.add_done_callback(lambda done, turn=turn: turn.set_result(done.result()))
    futures = [reading.get(adapter.name) for adapter in adapters]
    for adapter, future in zip(adapters, futures):
        kept = future is None
        fetched = _Fetched() if future is None else future.result()
        log = _source_log(adapter.name)
        for problem, count in sorted(fetched.problems.items()):
            log.info("%s: %d", problem, count)
        if adapter.warn_about is not None:
            # One warning for all, because GitHub shows only the first ten of a step.
            to_check = [
                f"{problem}: {count}"
                for problem, count in sorted(fetched.problems.items())
                if adapter.warn_about in problem
            ]
            if to_check:
                warnings.append(f"{adapter.name}: published without price, {'; '.join(to_check)}")

        drop_ok = "all" in accept_drop or adapter.name in accept_drop
        tolerated_loss = history.SMALL_LOSS if adapter.parts else 0
        details: dict[str, str] = {}
        # Also one warning for all parts with the same problem.
        to_warn: dict[str, list[str]] = {}
        for unit in adapter.units():
            log = _source_log(unit.name)
            new_result, failure = fetched.results.get(unit.name), fetched.failures.get(unit.name)
            previous_history = previous.histories.get(unit.name)
            state_error = previous.errors.get(unit.name) or previous.index_error
            usable = new_result is not None and bool(new_result.points) and bool(new_result.counts.sites)
            if state_error is not None:
                if not usable:
                    raise state_error
                warnings.append(f"{unit.name}: new result published without comparison, {state_error}")
            if previous_history is None:
                listed = _listed_counts(previous.index, unit.name, _publishable(unit, descriptions))
                if listed is not None:
                    # The index states points instead of sites. It counts prices that were chosen while combining,
                    # and the choice is not made yet, so every point with a choice counts as one with a price.
                    lower = not usable or history.is_dropped(
                        Counts(
                            len(new_result.points),
                            _count_source(
                                tuple(germany.with_first_tariffs(new_result.points, now)), now, limits.units_per_euro
                            ).priced_points,
                        ),
                        Counts(*listed),
                        tolerated_loss,
                    )
                    unusable = previous.unusable.get(unit.name)
                    problem = (
                        f"{unit.name} is published, but its history is"
                        f" {'missing' if unusable is None else f'unusable ({unusable})'}"
                    )
                    if lower and not drop_ok:
                        raise (_OptionalStateError if optional else PreviousStateError)(
                            f"{problem} and there is no new result that could replace it."
                            f" To publish anyway, accept a drop of {adapter.name}."
                        )
                    if lower:
                        # The index states no sites per source. A source has at most as many sites as points.
                        accepted_loss += max(listed[0] - (new_result.counts.sites if usable else 0), 0)
                    warnings.append(problem)

            choice = history.choose(
                new_result, previous_history, now, accept_drop=drop_ok, tolerated_loss=tolerated_loss
            )
            if kept:
                # Chosen like after a failure, so the history is saved unchanged, but nothing has failed.
                choice = replace(choice, reason=Reason.KEPT)
            source_reasons[unit.name] = str(choice.reason)
            detail = f"{choice.reason} ({failure})" if failure else str(choice.reason)
            details[unit.name] = detail
            log.info(
                "%s (points=%d, expired=%s, sites_lost=%d)",
                choice.reason,
                len(choice.points),
                choice.expired,
                choice.sites_lost,
                extra={"reason": detail},
            )
            is_lookup = bool(unit.lookup_parts)
            if not choice.points:
                missing.append(unit.name)
                absent = "not available for choosing prices" if is_lookup else "not in the dataset"
                if kept:
                    log.info("%s, there is no earlier result to keep", absent)
                else:
                    to_warn.setdefault(f"{absent}, {detail}", []).append(unit.name)
            elif choice.reason not in (Reason.NEW, Reason.FIRST) and (not kept or choice.expired):
                if choice.reason in (Reason.FAILED, Reason.EMPTY, Reason.DROPPED, Reason.KEPT):
                    detail += f", using the result of {choice.data_time:%Y-%m-%d}"
                if choice.expired:
                    detail += ", which has expired and is " + (
                        "no longer used for choosing prices" if is_lookup else "published without prices"
                    )
                to_warn.setdefault(detail, []).append(unit.name)
            if choice.history is not None:
                histories_to_save.append((unit.name, choice.history))
            if is_lookup:
                # Its sites are not in the dataset, so none of them can be lost there.
                lookup_points.extend(choice.points)
                continue
            if choice.data_time is not None:
                source_times[unit.name] = choice.data_time
            accepted_loss += choice.sites_lost
            expired = expired or choice.expired
            (expired_points if choice.expired else all_points).extend(choice.points)
            if unit.is_register:
                register_sources.add(unit.name)
                if unit.covered_by_unpriced:
                    covered_by_unpriced.add(unit.name)
        warnings += [f"{', '.join(names)}: {problem}" for problem, names in to_warn.items()]
        if adapter.parts:
            reason = _reason_of_parts(details, source_reasons)
            _source_log(adapter.name).info("%s", reason, extra={"reason": reason})

    with _stage(f"{prefix}combining"):
        combined_problems: Counter[str] = Counter()
        # Before the other steps, and not in the histories, so that a missing lookup never freezes another source.
        assigned = germany.with_assigned_tariffs([*all_points, *expired_points], lookup_points, now, combined_problems)
        # Step 6: run Tesla removal again in case a reused history predates a new Tesla rule.
        no_tesla = without_tesla(assigned, combined_problems)
        # Step 7: keep each EVSE ID from the first (most preferred) source only.
        deduped = without_duplicates(no_tesla, combined_problems)
        # Step 8: build sites and compute prices.
        # Register entries that may be left out next must not rename the sites of other sources.
        sites = build_sites(deduped, now, limits.units_per_euro, secondary=covered_by_unpriced)
        # Step 9: drop register entries within 100 m of a charger of the same speed that makes them needless.
        sites = without_covered_register_entries(sites, register_sources, combined_problems, covered_by_unpriced)
    if combined_problems:
        _LOG.info("combined problems: %s", dict(combined_problems))

    with _stage(f"{prefix}writing"):
        source_infos = _source_infos(sites, descriptions, source_times, now)
        # Step 10: write dataset files into the empty directory (index.json last), then histories beside them.
        write_dataset(output, sites, source_infos, created=now, licence=licence)
        for name, saved_history in histories_to_save:
            history.save(output / "history" / f"{name}.json.gz", saved_history)
    return _Built(accepted_loss, expired, missing)


def _reason_of_parts(details: Mapping[str, str], reasons: Mapping[str, str]) -> str:
    """One text for the reasons of all parts of a source. Names the parts that did not give the result used."""
    if len(set(details.values())) == 1:
        return next(iter(details.values()))
    good: Counter[str] = Counter()
    others: dict[str, list[str]] = {}
    for name in details:
        if (reason := reasons[name]) in (Reason.NEW, Reason.FIRST):
            good[reason] += 1
        else:
            others.setdefault(reason, []).append(name.partition("/")[2])
    texts = [f"{count} of {len(details)} parts: {reason}" for reason, count in good.items()]
    return "; ".join(texts + [f"{reason}: {', '.join(names)}" for reason, names in others.items()])


def _listed_counts(
    index: Mapping[str, Any] | None, source_name: str, publishable: Callable[[str, str], bool]
) -> tuple[int, int] | None:
    """Points and priced points that the published index states for a source or `source/part`, None if it is not in it."""
    sources = index.get("sources") if index is not None else None
    if not isinstance(sources, dict):
        return None
    records = []
    for key, record in sources.items():
        source, _, part = key.partition("/")
        if source_name in (source, key) and publishable(source, part) and isinstance(record, dict):
            records.append(record)
    if not records:
        return None
    points, priced = (
        sum(r[name] for r in records if type(r.get(name)) is int) for name in ("points", "pricedPoints")
    )
    return points, priced


def _count_source(
    points: Sequence[ChargingPoint], now: datetime, units_per_euro: Mapping[str, Decimal]
) -> Counts:
    """Counts distinct sites and priced points for a single source."""
    site_keys = {(round(p.latitude, 5) + 0.0, round(p.longitude, 5) + 0.0, (p.operator or p.party or "").casefold()) for p in points}
    known: dict[tuple[object, ...], bool] = {}
    priced_points = 0
    for point in points:
        key = (
            point.source_key,
            point.country,
            point.time_zone,
            point.party,
            point.operator,
            point.power_kw,
            point.tariffs,
        )
        if key not in known:
            known[key] = price_of(point, now, units_per_euro) is not None
        if known[key]:
            priced_points += 1
    return Counts(sites=len(site_keys), priced_points=priced_points)


def _source_infos(
    sites: Sequence[Any],
    descriptions: Mapping[str, SourceDescription],
    source_times: Mapping[str, datetime],
    fallback: datetime,
) -> dict[str, SourceInfo]:
    keys = {power_class.source_key for site in sites for power_class in site.classes}
    infos: dict[str, SourceInfo] = {}
    for key in sorted(keys):
        description = descriptions[key]
        base = key.partition("/")[0]
        updated = source_times.get(key) or source_times.get(base) or fallback
        infos[key] = SourceInfo(
            name=description.name,
            credit=description.credit,
            licence=description.licence,
            updated=updated,
            changes=description.changes,
            url=description.url,
        )
    return infos


def _previous_file(previous_dir: Path | None, previous_url: str | None, rel: str, cache_dir: Path) -> Path | None:
    """A file of the published dataset, None if there is none."""
    if previous_dir is not None:
        candidate = previous_dir / rel
        return candidate if candidate.exists() else None
    if not previous_url:
        return None
    target = cache_dir / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        download(f"{previous_url.rstrip('/')}/{rel}", target)
    except DownloadError as error:
        if error.status == 404:
            return None
        raise PreviousStateError(f"the published {rel} cannot be downloaded: {error}") from error
    return target


def _load_previous_index(
    previous_dir: Path | None, previous_url: str | None, cache_dir: Path
) -> Mapping[str, Any] | None:
    path = _previous_file(previous_dir, previous_url, "index.json", cache_dir)
    if path is None:
        return None
    try:
        index = json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        raise PreviousStateError(f"the published index.json cannot be read: {error}") from error
    if not isinstance(index, dict):
        raise PreviousStateError("the published index.json is not an object")
    return index


def _parse_names(raw: str) -> set[str]:
    return {part.strip() for part in raw.split(",") if part.strip()}


def _annotation(level: str, message: str) -> str:
    """A line that GitHub Actions shows with the run. It must not contain line breaks."""
    return f"::{level}::{' '.join(message.split()).replace('%', '%25')}"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and validate the ad-hoc EV charger datasets.")
    parser.add_argument("--output", type=Path, required=True, help="Empty or non-existent output directory.")
    parser.add_argument("--work-dir", type=Path, default=None, help="Directory for downloaded raw files.")
    parser.add_argument("--previous-dir", type=Path, default=None, help="Local directory of the previous run.")
    parser.add_argument("--previous-url", default=None, help="Base URL of the published dataset.")
    parser.add_argument(
        "--accept-drop",
        default="",
        help="Comma-separated source names (or 'all') whose >30%% drop should be accepted manually.",
    )
    parser.add_argument(
        "--sources",
        default="",
        help="Optional comma-separated subset of source names to run.",
    )
    parser.add_argument(
        "--keep",
        default="",
        help="Comma-separated source names that are not read; their last good result is used."
        " A name that --sources leaves out is ignored.",
    )
    parser.add_argument(
        "--patient",
        default="",
        help="Comma-separated source names that wait longer for a busy server, while others are read.",
    )
    parser.add_argument(
        "--progress-check",
        action="store_true",
        help=f"Publish the progress as the check run '{progress.CHECK_NAME}' of a GitHub Actions run.",
    )
    args = parser.parse_args(argv)

    names = [a.name for a in (*MAIN_ADAPTERS, SFOE_ADAPTER)]
    for option, value, allowed in (
        ("--sources", args.sources, names),
        ("--keep", args.keep, names),
        ("--patient", args.patient, [a.name for a in (*MAIN_ADAPTERS, SFOE_ADAPTER) if a.fetch_patiently]),
        ("--accept-drop", args.accept_drop, ["all", *names]),
    ):
        if unknown := _parse_names(value) - set(allowed):
            parser.error(f"{option}: unknown {', '.join(sorted(unknown))}; valid are {', '.join(allowed)}")

    selected = _parse_names(args.sources)
    main_adapters = tuple(a for a in MAIN_ADAPTERS if not selected or a.name in selected)
    sfoe_adapter = SFOE_ADAPTER if not selected or SFOE_ADAPTER.name in selected else None
    accept_drop = _parse_names(args.accept_drop)

    selected_names = [a.name for a in (*main_adapters, sfoe_adapter) if a is not None]
    collected = progress.Progress(selected_names)
    console = progress.console_handler(collected.start)
    package_log = logging.getLogger("ev_price_data")
    level = package_log.level
    package_log.setLevel(logging.INFO)
    for handler in (console, collected):
        package_log.addHandler(handler)
    check = progress.check_run(collected, os.environ) if args.progress_check else None
    if check is not None:
        check.start()

    def execute(work: Path) -> RunSummary:
        return run_pipeline(
            args.output,
            work,
            main_adapters=main_adapters,
            sfoe_adapter=sfoe_adapter,
            previous_dir=args.previous_dir,
            previous_url=args.previous_url,
            accept_drop=accept_drop,
            keep=_parse_names(args.keep),
            patient=_parse_names(args.patient),
        )

    def publish() -> int:
        try:
            if args.work_dir is not None:
                summary = execute(args.work_dir)
            else:
                # A source that was still being read when the run failed may still be writing here.
                with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
                    summary = execute(Path(tmp))
        except PreviousStateError as error:
            print(_annotation("error", f"Nothing published: {error}"))
            return 1

        for warning in summary.source_warnings:
            print(_annotation("warning", warning))
        for warning in summary.report.warnings:
            print(_annotation("warning", f"main: {warning}"))
        for error in summary.report.errors:
            print(_annotation("error", f"main: {error}"))
        if summary.sfoe_report is not None:
            for problem in (*summary.sfoe_report.warnings, *summary.sfoe_report.errors):
                print(_annotation("warning", f"sfoe: {problem}"))
        if (outputs := os.environ.get("GITHUB_OUTPUT")) and not summary.report.errors:
            # For later steps of the workflow.
            with open(outputs, "a", encoding="utf-8") as file:
                file.write(f"missing_sources={' '.join(summary.missing_sources)}\n")
                # Without any, the workflow needs no second build. All parts of a source are kept together.
                kept = dict.fromkeys(
                    name.partition("/")[0] for name, reason in summary.source_reasons.items() if reason == Reason.KEPT
                )
                file.write(f"kept_sources={' '.join(kept)}\n")
                # Also those whose history stands in. The second build reads Italy again if it is one.
                failed = (name for name, reason in summary.source_reasons.items() if reason == Reason.FAILED)
                file.write(f"failed_sources={' '.join(failed)}\n")

        return 1 if summary.report.errors else 0

    conclusion = "failure"
    try:
        code = publish()
        conclusion = "success" if code == 0 else "failure"
        return code
    except KeyboardInterrupt:
        conclusion = "cancelled"
        raise
    finally:
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            try:
                with open(path, "a", encoding="utf-8", errors="replace") as file:
                    file.write(collected.table())
            except Exception as error:  # The summary must never fail a build.
                _LOG.warning("no summary written: %s", error)
        if check is not None:
            check.close(conclusion)
        for handler in (console, collected):
            package_log.removeHandler(handler)
        package_log.setLevel(level)


if __name__ == "__main__":
    raise SystemExit(main())
