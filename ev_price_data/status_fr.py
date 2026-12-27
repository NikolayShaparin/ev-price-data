"""France live status tiles: QualiCharge dynamic status joined with static positions.

Writes small Web Mercator tiles (`9/<x>/<y>.json`, schema 1) and a compact `index.json` for a
separate branch (`status-fr`) that is replaced each run so Git history does not grow. Input that is
incomplete or implausible ends the run with an error, so the files published before stay as they are.
Includes Tesla points because QualiCharge is published under Licence Ouverte 2.0.
"""

import argparse
import csv
import json
import math
import re
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from .dataset import tile_at
from .download import DownloadError, download
from .sources import france

SCHEMA_VERSION = 1
TILE_ZOOM = 9
DYNAMIC_URL = "https://www.data.gouv.fr/api/1/datasets/r/411443b1-6667-473f-8217-1c57c167408f"

MAX_STATUS_AGE = timedelta(days=30)
"""IDs that were replaced stay in the source with the status they had last. A status that has not changed
for this long is not taken as free, and a point of Tesla with such a status is taken as retired."""
FUTURE_TOLERANCE = timedelta(minutes=5)
"""How far a time of change may be ahead of the delivery because clocks differ."""
# Far below the usual size of the register, which has more than 90,000 points in both files.
MIN_STATIC_POSITIONS = 70_000
MIN_JOINED_POINTS = 70_000
MIN_JOIN_RATE = 0.9
"""Share of the points with a status for which the static file has a position."""

_STATIC_COLUMNS = ("id_pdc_itinerance", "nom_operateur", "coordonneesXY")
_DYNAMIC_COLUMNS = ("id_pdc_itinerance", "etat_pdc", "occupation_pdc", "horodatage")
_MAX_FIELD_LENGTH = 1 << 26
_COORDS_RE = re.compile(r"^\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]\s*$")
_NON_ALNUM = re.compile(r"[^0-9A-Za-z]+")


class InputError(Exception):
    """A downloaded file cannot be what it should be."""


@dataclass(frozen=True)
class StaticPoint:
    lat: float
    lon: float
    is_tesla: bool


def normalize_id(raw: str) -> str:
    """Removes everything except ASCII letters and digits and uppercases, per schema 1."""
    return _NON_ALNUM.sub("", raw).upper()


def map_status(etat_pdc: str, occupation_pdc: str) -> str:
    """Maps QualiCharge `etat_pdc` + `occupation_pdc` to compact status code (`f`/`o`/`x`/`u`)."""
    etat = etat_pdc.strip().lower()
    occ = occupation_pdc.strip().lower()
    if etat == "hors_service":
        return "x"
    if etat == "en_service":
        if occ == "libre":
            return "f"
        if occ in ("occupe", "occupé", "reserve", "réservé"):
            return "o"
    return "u"


def is_tesla_point(norm_id: str, operator_name: str) -> bool:
    """True when the point is operated by Tesla (`FRTSL` prefix or operator name)."""
    if len(norm_id) >= 5 and norm_id[:5] == "FRTSL":
        return True
    op = operator_name.strip().lower()
    return op == "tesla" or op.startswith(("tesla ", "tesla,", "tesla/"))


def _parse_coords(raw: str) -> tuple[float, float] | None:
    match = _COORDS_RE.match(raw)
    if match is None:
        return None
    lon = float(match.group(1))
    lat = float(match.group(2))
    if not (math.isfinite(lat) and math.isfinite(lon) and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def _format_time(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_timestamp(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    candidate = text.replace(" ", "T")
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _rows(path: Path, columns: tuple[str, ...]) -> Iterator[dict[str, str]]:
    csv.field_size_limit(_MAX_FIELD_LENGTH)
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [name for name in columns if name not in (reader.fieldnames or ())]
        if missing:
            raise InputError(f"{path.name}: missing columns {', '.join(missing)}")
        yield from reader


def read_static_positions(path: Path) -> dict[str, StaticPoint]:
    """Reads `(lat, lon, is_tesla)` keyed by normalized `id_pdc_itinerance` from QualiCharge static CSV."""
    positions: dict[str, StaticPoint] = {}
    for row in _rows(path, _STATIC_COLUMNS):
        raw_id = (row.get("id_pdc_itinerance") or "").strip()
        if not raw_id:
            continue
        coords = _parse_coords(row.get("coordonneesXY") or "")
        if coords is None:
            continue
        norm = normalize_id(raw_id)
        if not norm:
            continue
        lat, lon = coords
        op = row.get("nom_operateur") or ""
        positions[norm] = StaticPoint(lat=round(lat, 5), lon=round(lon, 5), is_tesla=is_tesla_point(norm, op))
    return positions


def delivery_time(dynamic_csv: Path, response_time: datetime) -> datetime:
    """The time of the data: the newest time of change, but not later than the response.

    The response time alone does not tell it, as the file can be served long after it stopped changing.
    """
    latest = response_time + FUTURE_TOLERANCE
    changes = (_parse_timestamp(row.get("horodatage") or "") for row in _rows(dynamic_csv, _DYNAMIC_COLUMNS))
    newest = max((change for change in changes if change is not None and change <= latest), default=None)
    if newest is None:
        raise InputError(f"{dynamic_csv.name}: no usable time of change")
    return min(newest, response_time)


def build_tiles(
    dynamic_csv: Path,
    positions: Mapping[str, StaticPoint],
    delivered_at: datetime,
) -> tuple[dict[tuple[int, int], list[dict[str, Any]]], Counter[str]]:
    """Joins dynamic status rows with static positions and groups compact entries into zoom-9 tiles.

    `delivered_at` is the moment against which the age of each status is measured.
    """
    tiles: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    stats: Counter[str] = Counter()
    seen: set[str] = set()
    for row in _rows(dynamic_csv, _DYNAMIC_COLUMNS):
        raw_id = (row.get("id_pdc_itinerance") or "").strip()
        norm = normalize_id(raw_id)
        if not norm:
            stats["missing_id"] += 1
            continue
        pos = positions.get(norm)
        if pos is None:
            stats["no_position"] += 1
            continue
        if norm in seen:
            stats["duplicate"] += 1
            continue
        status = map_status(row.get("etat_pdc") or "", row.get("occupation_pdc") or "")
        changed = _parse_timestamp(row.get("horodatage") or "")
        if changed is not None and changed > delivered_at + FUTURE_TOLERANCE:
            changed = None
        outdated = changed is not None and delivered_at - changed > MAX_STATUS_AGE
        if outdated and pos.is_tesla:
            stats["retired"] += 1
            continue
        if status == "f" and (changed is None or outdated):
            status = "u"
        seen.add(norm)
        entry: dict[str, Any] = {
            "id": raw_id,
            "lat": pos.lat,
            "lon": pos.lon,
            "s": status,
        }
        if changed is not None:
            entry["t"] = _format_time(changed)
        if pos.is_tesla:
            entry["tsl"] = 1
            stats["tesla"] += 1
        key = tile_at(pos.lat, pos.lon, TILE_ZOOM)
        tiles[key].append(entry)
        stats[f"status_{status}"] += 1
        stats["points"] += 1
    return tiles, stats


def write_tiles(
    output: Path,
    tiles: Mapping[tuple[int, int], Iterable[dict[str, Any]]],
    delivered_at: datetime,
) -> dict[str, Any]:
    """Writes `9/<x>/<y>.json` files and `index.json` beneath `output` and returns the index object."""
    delivered_text = _format_time(delivered_at)
    output.mkdir(parents=True, exist_ok=True)
    tile_paths: list[str] = []
    total_points = 0
    for (x, y), entries in sorted(tiles.items()):
        sorted_entries = sorted(entries, key=lambda item: item["id"])
        total_points += len(sorted_entries)
        rel = f"{TILE_ZOOM}/{x}/{y}.json"
        tile_file = output / rel
        tile_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {"schema": SCHEMA_VERSION, "delivered": delivered_text, "points": sorted_entries}
        tile_file.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
        tile_paths.append(rel)
    index = {
        "schema": SCHEMA_VERSION,
        "delivered": delivered_text,
        "source": "QualiCharge (DGEC)",
        "licence": "LO-2.0",
        "licenceUrl": "https://github.com/etalab/licence-ouverte/blob/master/LO.md",
        "changes": "Converted to map tiles and reduced to the status of each point.",
        "points": total_points,
        "tiles": tile_paths,
    }
    (output / "index.json").write_text(json.dumps(index, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    return index


def download_static(target: Path) -> dict[str, StaticPoint]:
    """Downloads the static file and returns its positions. `target` only ever gets a usable file."""
    candidate = target.with_name(target.name + ".new")
    try:
        download(france.POINTS_URL, candidate)
        positions = _usable_positions(candidate)
        candidate.replace(target)
    finally:
        candidate.unlink(missing_ok=True)
    return positions


def _usable_positions(path: Path) -> dict[str, StaticPoint]:
    positions = read_static_positions(path)
    if len(positions) < MIN_STATIC_POSITIONS:
        raise InputError(f"{path.name}: only {len(positions)} positions")
    return positions


def _static_positions(path: Path) -> dict[str, StaticPoint]:
    """The positions from `path`, which is downloaded if it is missing or unusable."""
    if path.exists():
        try:
            return _usable_positions(path)
        except (InputError, csv.Error, UnicodeError) as error:
            print(f"Downloading the static file again: {error}", file=sys.stderr)
    path.parent.mkdir(parents=True, exist_ok=True)
    return download_static(path)


def download_dynamic(destination: Path) -> datetime:
    """Downloads the dynamic status CSV and returns the time of the response (UTC)."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    headers = download(DYNAMIC_URL, destination, compressed=True)
    return _parse_http_date(headers.get("Date")) or datetime.now(UTC)


def _parse_http_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _build(output: Path, static_csv: Path | None, dynamic_csv: Path | None, tmp_dir: Path) -> None:
    positions = _static_positions(static_csv if static_csv is not None else tmp_dir / "points.csv")
    if dynamic_csv is not None:
        response_time = datetime.fromtimestamp(dynamic_csv.stat().st_mtime, tz=UTC)
    else:
        dynamic_csv = tmp_dir / "dynamique.csv"
        response_time = download_dynamic(dynamic_csv)

    delivered_at = delivery_time(dynamic_csv, response_time)
    tiles, stats = build_tiles(dynamic_csv, positions, delivered_at)
    joined = stats["points"] + stats["retired"]
    if joined < MIN_JOINED_POINTS:
        raise InputError(f"only {joined} points with a status and a position")
    if joined / (joined + stats["no_position"]) < MIN_JOIN_RATE:
        raise InputError(f"no position for {stats['no_position']} of {joined + stats['no_position']} points")
    index = write_tiles(output, tiles, delivered_at)
    print(
        f"Wrote {len(index['tiles'])} tiles with {index['points']} points, delivered {index['delivered']} "
        f"(tesla={stats['tesla']}, retired={stats['retired']}, free={stats['status_f']}, "
        f"occ={stats['status_o']}, ooo={stats['status_x']}, unk={stats['status_u']}, "
        f"no_pos={stats['no_position']})",
        file=sys.stderr,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build France live status tiles (zoom 9).")
    parser.add_argument("--output", type=Path, required=True, help="Output directory for tiles and index.json.")
    parser.add_argument("--static-csv", type=Path, default=None, help="Path to cached statique.csv.")
    parser.add_argument("--dynamic-csv", type=Path, default=None, help="Optional local dynamique.csv (skips download).")
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        try:
            _build(args.output, args.static_csv, args.dynamic_csv, Path(tmp))
        except (DownloadError, InputError, csv.Error, UnicodeError) as error:
            print(f"Nothing written: {error}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
