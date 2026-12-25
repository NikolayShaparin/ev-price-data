"""Complete daily pipeline run for the ODbL dataset and the separate Swiss SFOE dataset.

Follows the 11 steps documented in README.md: each source is read, filtered, counted and checked
against its history independently; then all chosen points are filtered for Tesla again, deduplicated
in source preference order, built into sites, cleaned of covered register entries, written and
validated before publication.
"""

import argparse
import json
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from . import history
from .checks import PriceLimits, Report, check_dataset
from .dataset import CHANGES, ODBL, Licence, SourceInfo, write_dataset
from .download import DownloadError, download
from .duplicates import without_covered_register_entries, without_duplicates
from .exchange_rates import download_rates, read_rates
from .history import Counts, History, HistoryError, Result
from .model import ChargingPoint
from .prices import MAX_EUR_PER_FEE, MAX_EUR_PER_KWH, MIN_EUR_PER_KWH, price_of
from .sites import build_sites
from .sources import belgium, france, germany, italy, netherlands, switzerland
from .tesla import without_tesla

CC_BY_4 = Licence("CC-BY-4.0", "https://creativecommons.org/licenses/by/4.0/")
CC0_1 = Licence("CC0-1.0", "https://creativecommons.org/publicdomain/zero/1.0/")
LO_2 = Licence("LO-2.0", "https://github.com/etalab/licence-ouverte/blob/master/LO.md")
SFOE_LICENCE = Licence(
    "Open use (source required; commercial use requires permission)",
    "https://opendata.swiss/de/dataset/ladestationen-fuer-elektroautos",
)


@dataclass(frozen=True)
class SourceDescription:
    """Static attribution metadata for one published source key (without `updated`)."""

    name: str
    credit: str
    licence: Licence
    changes: str = CHANGES


_MOBIDATA_CHANGES = (
    CHANGES + " Obtained via MobiData BW OCPDB (https://mobidata-bw.de/dataset/e-ladesaulen, dl-de/by-2-0)."
)
_BE_EXPORT_CHANGES = (
    CHANGES
    + " Derived from open EV charging data published via the Belgian National Access Point"
    " (transportdata.be) under AFIR Article 20, via the jeroentrappers/charging export (ODbL-1.0)."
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
    ),
    "ndw": SourceDescription(
        name="NDW DOT-NL (Netherlands)",
        credit="NDW / DOT-NL",
        licence=CC0_1,
    ),
    "ocpdb/datex2_ecomovement": SourceDescription(
        name="Eco-Movement via OCPDB (Germany)",
        credit="Eco-Movement, MobiData BW",
        licence=CC_BY_4,
        changes=_MOBIDATA_CHANGES,
    ),
    "ocpdb/datex2_chargecloud": SourceDescription(
        name="chargecloud via OCPDB (Germany)",
        credit="chargecloud GmbH, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
    ),
    "ocpdb/datex2_enbw": SourceDescription(
        name="EnBW via OCPDB (Germany)",
        credit="EnBW AG, MobiData BW",
        licence=CC_BY_4,
        changes=_MOBIDATA_CHANGES,
    ),
    "ocpdb/datex2_smatrics": SourceDescription(
        name="SMATRICS via OCPDB (Germany)",
        credit="SMATRICS, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
    ),
    "ocpdb/datex2_ewe": SourceDescription(
        name="EWE via OCPDB (Germany)",
        credit="EWE, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
    ),
    "ocpdb/datex2_inergia": SourceDescription(
        name="INERGIA via OCPDB (Germany)",
        credit="INERGIA GmbH, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
    ),
    "ocpdb/datex2_taubert": SourceDescription(
        name="Taubert Consulting via OCPDB (Germany)",
        credit="Taubert Consulting GmbH, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
    ),
    "ocpdb/datex2_wirelane": SourceDescription(
        name="Wirelane via OCPDB (Germany)",
        credit="Wirelane GmbH, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
    ),
    "ocpdb/datex2_e_clearing_net": SourceDescription(
        name="e-clearing.net via OCPDB (Germany)",
        credit="smartlab / e-clearing.net, MobiData BW",
        licence=CC0_1,
        changes=_MOBIDATA_CHANGES,
    ),
    "charging_export/ecomovement": SourceDescription(
        name="Eco-Movement via charging export (Belgium)",
        credit="Eco-Movement, transportdata.be, jeroentrappers/charging",
        licence=CC_BY_4,
        changes=_BE_EXPORT_CHANGES,
    ),
    "charging_export/monta": SourceDescription(
        name="Monta via charging export (Belgium)",
        credit="Monta, transportdata.be, jeroentrappers/charging",
        licence=CC_BY_4,
        changes=_BE_EXPORT_CHANGES,
    ),
    "charging_export/indigo": SourceDescription(
        name="Group INDIGO via charging export (Belgium)",
        credit="Group INDIGO, transportdata.be, jeroentrappers/charging",
        licence=ODBL,
        changes=_BE_EXPORT_CHANGES,
    ),
    "osm": SourceDescription(
        name="OpenStreetMap (Italy, San Marino, Vatican City)",
        credit="OpenStreetMap contributors",
        licence=ODBL,
        changes=_OSM_CHANGES,
    ),
    "sfoe": SourceDescription(
        name="SFOE ich tanke strom (Switzerland, Liechtenstein)",
        credit="Swiss Federal Office of Energy (SFOE), ich tanke strom",
        licence=SFOE_LICENCE,
    ),
}
"""Every source key that may be published, with its required credit and licence."""


@dataclass(frozen=True)
class SourceAdapter:
    """One runnable source in the pipeline."""

    name: str
    fetch: Callable[[Path, Counter[str], datetime], tuple[list[ChargingPoint], datetime]]
    is_register: bool = False
    """Entries without a price from register sources are dropped within 100 m of a priced charger of the same speed."""


def _fetch_france(directory: Path, problems: Counter[str], now: datetime) -> tuple[list[ChargingPoint], datetime]:
    points_file, tariffs_file = france.download_files(directory)
    return list(france.read_points(points_file, tariffs_file, problems)), now


def _fetch_netherlands(directory: Path, problems: Counter[str], now: datetime) -> tuple[list[ChargingPoint], datetime]:
    locations_file, tariffs_file = netherlands.download_files(directory)
    return list(netherlands.read_points(locations_file, tariffs_file, problems)), now


def _fetch_germany(directory: Path, problems: Counter[str], now: datetime) -> tuple[list[ChargingPoint], datetime]:
    tariffs_pages, association_pages, location_pages = germany.download_files(directory)
    return list(germany.read_points(tariffs_pages, association_pages, location_pages, problems)), now


def _fetch_belgium(directory: Path, problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
    index_path, ndjson_paths = belgium.download_files(directory)
    return list(belgium.read_points(ndjson_paths, problems)), belgium.data_time(index_path)


def _fetch_italy(directory: Path, problems: Counter[str], _now: datetime) -> tuple[list[ChargingPoint], datetime]:
    data_file = italy.download_file(directory)
    return list(italy.read_points(data_file, problems)), italy.data_time(data_file)


def _fetch_switzerland(directory: Path, problems: Counter[str], now: datetime) -> tuple[list[ChargingPoint], datetime]:
    location_pages, tariff_pages = switzerland.download_files(directory)
    return list(switzerland.read_points(location_pages, tariff_pages, problems)), now


# Ordered by preference: direct official sources come before the third-party export and the register.
MAIN_ADAPTERS: tuple[SourceAdapter, ...] = (
    SourceAdapter("qualicharge", _fetch_france),
    SourceAdapter("ndw", _fetch_netherlands),
    SourceAdapter("ocpdb", _fetch_germany),
    SourceAdapter("charging_export", _fetch_belgium),
    SourceAdapter("osm", _fetch_italy, is_register=True),
)
SFOE_ADAPTER = SourceAdapter("sfoe", _fetch_switzerland)


@dataclass(frozen=True)
class RunSummary:
    report: Report
    sfoe_report: Report | None
    accepted_loss: int
    sfoe_accepted_loss: int
    source_reasons: dict[str, str]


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
    log: Callable[[str], None] = print,
) -> RunSummary:
    """Runs the complete daily build into `output` (which must be empty or not exist yet)."""
    run_time = now or datetime.now(UTC)
    if run_time.tzinfo is None:
        raise ValueError(f"Time without time zone: {run_time}")
    if units_per_euro is None:
        rates_dir = work_dir / "rates"
        rates_dir.mkdir(parents=True, exist_ok=True)
        units_per_euro = read_rates(download_rates(rates_dir))
    limits = PriceLimits(MIN_EUR_PER_KWH, MAX_EUR_PER_KWH, MAX_EUR_PER_FEE, units_per_euro)

    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise FileExistsError(f"Not empty: {output}")

    source_reasons: dict[str, str] = {}
    main_report, main_loss = _build_dataset(
        output=output,
        work_dir=work_dir,
        adapters=main_adapters,
        descriptions=descriptions,
        limits=limits,
        licence=ODBL,
        now=run_time,
        previous_dir=previous_dir,
        previous_url=previous_url,
        history_prefix="history",
        index_rel="index.json",
        accept_drop=accept_drop,
        source_reasons=source_reasons,
        log=log,
    )

    sfoe_report: Report | None = None
    sfoe_loss = 0
    sfoe_other_files: list[str] = []
    if sfoe_adapter is not None:
        sfoe_output = output / "sfoe"
        sfoe_report, sfoe_loss = _build_dataset(
            output=sfoe_output,
            work_dir=work_dir,
            adapters=(sfoe_adapter,),
            descriptions=descriptions,
            limits=limits,
            licence=SFOE_LICENCE,
            now=run_time,
            previous_dir=previous_dir / "sfoe" if previous_dir is not None else None,
            previous_url=f"{previous_url.rstrip('/')}/sfoe" if previous_url else None,
            history_prefix="history",
            index_rel="index.json",
            accept_drop=accept_drop,
            source_reasons=source_reasons,
            log=log,
        )
        sfoe_other_files = sorted(
            file.relative_to(output).as_posix() for file in sfoe_output.rglob("*") if file.is_file()
        )

    main_history_files = sorted(
        file.relative_to(output).as_posix()
        for file in (output / "history").rglob("*")
        if file.is_file()
    ) if (output / "history").exists() else []
    previous_main_index = _load_previous_index(previous_dir, previous_url, "index.json")
    checked_main = check_dataset(
        output,
        limits,
        previous_main_index,
        accepted_loss=main_loss,
        other_files=[*main_history_files, *sfoe_other_files],
    )
    # Merge any write-time errors captured before final check (currently none unless empty).
    checked_main.errors = [*main_report.errors, *checked_main.errors]
    checked_main.warnings = [*main_report.warnings, *checked_main.warnings]

    return RunSummary(
        report=checked_main,
        sfoe_report=sfoe_report,
        accepted_loss=main_loss,
        sfoe_accepted_loss=sfoe_loss,
        source_reasons=source_reasons,
    )


def _build_dataset(
    *,
    output: Path,
    work_dir: Path,
    adapters: Sequence[SourceAdapter],
    descriptions: Mapping[str, SourceDescription],
    limits: PriceLimits,
    licence: Licence,
    now: datetime,
    previous_dir: Path | None,
    previous_url: str | None,
    history_prefix: str,
    index_rel: str,
    accept_drop: Collection[str],
    source_reasons: dict[str, str],
    log: Callable[[str], None],
) -> tuple[Report, int]:
    all_points: list[ChargingPoint] = []
    source_times: dict[str, datetime] = {}
    register_sources: set[str] = set()
    histories_to_save: list[tuple[str, History]] = []
    accepted_loss = 0

    for adapter in adapters:
        source_dir = work_dir / adapter.name
        source_dir.mkdir(parents=True, exist_ok=True)
        problems: Counter[str] = Counter()
        previous_history = _load_previous_history(
            adapter.name,
            previous_dir,
            previous_url,
            history_prefix,
            work_dir / "previous-history",
            log,
        )
        new_result: Result | None = None
        try:
            raw_points, data_time = adapter.fetch(source_dir, problems, now)
            filtered = list(without_tesla(raw_points, problems))
            counts = _count_source(filtered, now, limits.units_per_euro)
            new_result = Result(tuple(filtered), data_time, now, counts)
        except Exception as error:  # One source failing must never affect another source.
            log(f"[{adapter.name}] failed: {type(error).__name__}: {error}")

        drop_ok = "all" in accept_drop or adapter.name in accept_drop
        choice = history.choose(new_result, previous_history, now, accept_drop=drop_ok)
        source_reasons[adapter.name] = str(choice.reason)
        log(
            f"[{adapter.name}] {choice.reason}"
            f" (points={len(choice.points)}, expired={choice.expired}, sites_lost={choice.sites_lost})"
        )
        if choice.history is not None:
            histories_to_save.append((adapter.name, choice.history))
        if choice.data_time is not None:
            source_times[adapter.name] = choice.data_time
        accepted_loss += choice.sites_lost
        all_points.extend(choice.points)
        if adapter.is_register:
            register_sources.add(adapter.name)

    combined_problems: Counter[str] = Counter()
    # Step 6: run Tesla removal again in case a reused history predates a new Tesla rule.
    no_tesla = without_tesla(all_points, combined_problems)
    # Step 7: keep each EVSE ID from the first (most preferred) source only.
    deduped = without_duplicates(no_tesla, combined_problems)
    # Step 8: build sites and compute prices.
    sites = build_sites(deduped, now, limits.units_per_euro)
    # Step 9: drop unpriced register entries within 100 m of a priced charger of the same speed.
    sites = without_covered_register_entries(sites, register_sources, combined_problems)
    if combined_problems:
        log(f"combined problems: {dict(combined_problems)}")

    source_infos = _source_infos(sites, descriptions, source_times, now)
    # Step 10: write dataset files into the empty directory (index.json last), then histories beside them.
    write_dataset(output, sites, source_infos, created=now, licence=licence)
    for name, saved_history in histories_to_save:
        history.save(output / history_prefix / f"{name}.json.gz", saved_history)

    if licence is ODBL:
        # Checked in caller after separate datasets are added to `other_files`.
        return Report(), accepted_loss

    history_files = (
        sorted(f.relative_to(output).as_posix() for f in (output / history_prefix).rglob("*") if f.is_file())
        if (output / history_prefix).exists()
        else []
    )
    previous_index = _load_previous_index(previous_dir, previous_url, index_rel)
    return check_dataset(output, limits, previous_index, accepted_loss=accepted_loss, other_files=history_files), accepted_loss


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
        )
    return infos


def _load_previous_history(
    source_name: str,
    previous_dir: Path | None,
    previous_url: str | None,
    history_prefix: str,
    cache_dir: Path,
    log: Callable[[str], None],
) -> History | None:
    rel = f"{history_prefix}/{source_name}.json.gz"
    target: Path | None = None
    if previous_dir is not None:
        candidate = previous_dir / rel
        if candidate.exists():
            target = candidate
    elif previous_url:
        cache_dir.mkdir(parents=True, exist_ok=True)
        candidate = cache_dir / f"{source_name}.json.gz"
        try:
            download(f"{previous_url.rstrip('/')}/{rel}", candidate)
            target = candidate
        except DownloadError as error:
            log(f"[{source_name}] no previous history downloaded: {error}")
            return None
    if target is None:
        return None
    try:
        return history.load(target)
    except HistoryError as error:
        log(f"[{source_name}] previous history ignored: {error}")
        return None


def _load_previous_index(
    previous_dir: Path | None,
    previous_url: str | None,
    index_rel: str,
) -> Mapping[str, Any] | None:
    try:
        if previous_dir is not None:
            path = previous_dir / index_rel
            return json.loads(path.read_bytes()) if path.exists() else None
        if previous_url:
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "index.json"
                download(f"{previous_url.rstrip('/')}/{index_rel}", path)
                return json.loads(path.read_bytes())
    except (OSError, ValueError, DownloadError):
        return None
    return None


def _parse_accept_drop(raw: str) -> set[str]:
    return {part.strip() for part in raw.split(",") if part.strip()}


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
    args = parser.parse_args(argv)

    selected = _parse_accept_drop(args.sources)
    main_adapters = tuple(a for a in MAIN_ADAPTERS if not selected or a.name in selected)
    sfoe_adapter = SFOE_ADAPTER if not selected or SFOE_ADAPTER.name in selected else None
    accept_drop = _parse_accept_drop(args.accept_drop)

    def execute(work: Path) -> RunSummary:
        return run_pipeline(
            args.output,
            work,
            main_adapters=main_adapters,
            sfoe_adapter=sfoe_adapter,
            previous_dir=args.previous_dir,
            previous_url=args.previous_url,
            accept_drop=accept_drop,
        )

    if args.work_dir is not None:
        summary = execute(args.work_dir)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            summary = execute(Path(tmp))

    for warning in summary.report.warnings:
        print(f"WARNING (main): {warning}")
    for error in summary.report.errors:
        print(f"ERROR (main): {error}", file=sys.stderr)
    if summary.sfoe_report is not None:
        for warning in summary.sfoe_report.warnings:
            print(f"WARNING (sfoe): {warning}")
        for error in summary.sfoe_report.errors:
            print(f"ERROR (sfoe): {error}", file=sys.stderr)

    failed = bool(summary.report.errors) or bool(summary.sfoe_report and summary.sfoe_report.errors)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
