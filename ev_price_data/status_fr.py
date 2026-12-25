"""France live status tiles: QualiCharge dynamic status joined with static positions.

Writes small Web Mercator tiles (`9/<x>/<y>.json`, schema 1) and a compact `index.json` for a
separate branch (`status-fr`) that is replaced each run so Git history does not grow.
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
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from .dataset import tile_at
from .download import TIMEOUT_SECONDS, USER_AGENT, download
from .sources import france

SCHEMA_VERSION = 1
TILE_ZOOM = 9
DYNAMIC_URL = "https://www.data.gouv.fr/api/1/datasets/r/411443b1-6667-473f-8217-1c57c167408f"

_MAX_FIELD_LENGTH = 1 << 26
_COORDS_RE = re.compile(r"^\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]\s*$")
_NON_ALNUM = re.compile(r"[^0-9A-Za-z]+")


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


def _format_timestamp(raw: str) -> str | None:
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
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_static_positions(path: Path) -> dict[str, StaticPoint]:
    """Reads `(lat, lon, is_tesla)` keyed by normalized `id_pdc_itinerance` from QualiCharge static CSV."""
    csv.field_size_limit(_MAX_FIELD_LENGTH)
    positions: dict[str, StaticPoint] = {}
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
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


def build_tiles(
    dynamic_csv: Path,
    positions: Mapping[str, StaticPoint],
    delivered_at: datetime,
) -> tuple[dict[tuple[int, int], list[dict[str, Any]]], Counter[str]]:
    """Joins dynamic status rows with static positions and groups compact entries into zoom-9 tiles."""
    csv.field_size_limit(_MAX_FIELD_LENGTH)
    tiles: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
    stats: Counter[str] = Counter()
    seen: set[str] = set()
    with dynamic_csv.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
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
            seen.add(norm)
            status = map_status(row.get("etat_pdc") or "", row.get("occupation_pdc") or "")
            entry: dict[str, Any] = {
                "id": raw_id,
                "lat": pos.lat,
                "lon": pos.lon,
                "s": status,
            }
            changed = _format_timestamp(row.get("horodatage") or "")
            if changed is not None:
                entry["t"] = changed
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
    delivered_text = delivered_at.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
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
        "points": total_points,
        "tiles": tile_paths,
    }
    (output / "index.json").write_text(json.dumps(index, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    return index


def download_dynamic(destination: Path) -> datetime:
    """Downloads the dynamic status CSV and returns the server delivery timestamp (UTC)."""
    request = Request(DYNAMIC_URL, headers={"User-Agent": USER_AGENT})
    destination.parent.mkdir(parents=True, exist_ok=True)
    with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        date_header = response.headers.get("Date")
        delivered_at = _parse_http_date(date_header) or datetime.now(UTC)
        with destination.open("wb") as handle:
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                handle.write(chunk)
    return delivered_at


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build France live status tiles (zoom 9).")
    parser.add_argument("--output", type=Path, required=True, help="Output directory for tiles and index.json.")
    parser.add_argument("--static-csv", type=Path, default=None, help="Path to cached statique.csv.")
    parser.add_argument("--dynamic-csv", type=Path, default=None, help="Optional local dynamique.csv (skips download).")
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        static_path = args.static_csv
        if static_path is None or not static_path.exists():
            static_target = static_path if static_path is not None else tmp_dir / "points.csv"
            download(france.POINTS_URL, static_target)
            static_path = static_target
        if args.dynamic_csv is not None:
            dynamic_path = args.dynamic_csv
            delivered_at = datetime.fromtimestamp(dynamic_path.stat().st_mtime, tz=UTC)
        else:
            dynamic_path = tmp_dir / "dynamique.csv"
            delivered_at = download_dynamic(dynamic_path)

        positions = read_static_positions(static_path)
        tiles, stats = build_tiles(dynamic_path, positions, delivered_at)
        index = write_tiles(args.output, tiles, delivered_at)
        print(
            f"Wrote {len(index['tiles'])} tiles with {index['points']} points "
            f"(tesla={stats['tesla']}, free={stats['status_f']}, occ={stats['status_o']}, "
            f"ooo={stats['status_x']}, unk={stats['status_u']}, no_pos={stats['no_position']})",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
