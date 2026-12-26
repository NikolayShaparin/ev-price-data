"""Italy, San Marino and Vatican City: the charging stations of OpenStreetMap, without prices.

About 10,000 elements and 5 MB, asked in small parts: San Marino with Vatican City, and Italy in
strips of latitude. See `openstreetmap` for how they are read.
"""

from . import openstreetmap

# The southern and northern edges of the strips, with about equal numbers of stations in each. The
# outermost edges are outside Italy.
_LATITUDES = (35.0, 40.836, 42.768, 44.134, 44.981, 45.472, 45.653, 45.898, 47.5)
_SMALL_COUNTRIES = ("SM", "VA")
_ITALY = openstreetmap.CountrySource(
    source="osm",
    time_zone="Europe/Rome",
    main_country="IT",
    parts=(
        (_SMALL_COUNTRIES, openstreetmap.area_query(_SMALL_COUNTRIES)),
        *((("IT",), query) for query in openstreetmap.strip_queries("IT", _LATITUDES, west=6.3, east=19.0)),
    ),
    seconds=180,
)

SOURCE = _ITALY.source
TIME_ZONE = _ITALY.time_zone
QUERIES = _ITALY.queries
download_files = _ITALY.download_files
data_time = _ITALY.data_time
read_points = _ITALY.read_points
