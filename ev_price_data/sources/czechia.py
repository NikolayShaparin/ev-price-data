"""Czechia: the charging stations of OpenStreetMap, without prices.

About 3,100 elements, asked in strips of latitude. See `openstreetmap` for how they are read.
"""

from . import openstreetmap

# The southern and northern edges of the strips, with about equal numbers of stations in each. The
# outermost edges are outside Czechia.
_LATITUDES = (48.4, 49.662, 50.078, 51.2)
_CZECHIA = openstreetmap.CountrySource(
    source="osm_cz",
    time_zone="Europe/Prague",
    main_country="CZ",
    parts=tuple(
        (("CZ",), query) for query in openstreetmap.strip_queries("CZ", _LATITUDES, west=12.0, east=19.0)
    ),
    seconds=120,
)

SOURCE = _CZECHIA.source
TIME_ZONE = _CZECHIA.time_zone
QUERIES = _CZECHIA.queries
download_files = _CZECHIA.download_files
data_time = _CZECHIA.data_time
read_points = _CZECHIA.read_points
