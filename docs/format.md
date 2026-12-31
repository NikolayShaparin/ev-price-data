# Published format, schema 1

The dataset is a set of static JSON files (UTF-8, no byte order mark) below one base URL:

| Path | Content |
|---|---|
| `index.json` | Existing tiles with their hashes, sources with credits |
| `all/10/<x>/<y>.json` | Every site in this map tile, with and without price |
| `fast/6/<x>/<y>.json` | The sites in this map tile that have at least one class of 50 kW or more **with a tariff** |
| `sfoe/index.json`, `sfoe/all/…`, `sfoe/fast/…` | Switzerland and Liechtenstein, as a separate dataset of the same format |
| `amenities.json` | [Places near Tesla Superchargers](#places-near-tesla-superchargers-amenitiesjson), as a separate database with its own format. It can be missing |
| `amenities/index.json`, `amenities/10/<x>/<y>.json` | [Places near other DC chargers](#places-near-other-dc-chargers-amenities) by map area, as a separate database with its own format. They can be missing |
| `LICENSE-DATA.md`, `NOTICE.md`, `sfoe/NOTICE.md` | Licences of the files, and the sources with their credits and changes |

The dataset is under ODbL 1.0, but records of sources listed as CC BY 4.0 stay under that licence. The dataset below `sfoe/` is **not** under ODbL: its `index.json` states the terms of the Swiss Federal Office of Energy, which require the source to be given and permission for commercial use. It can be missing, for example while its source fails; clients then show the rest.

The `history/` folders and their contents are for the next run of the pipeline, not for clients.

All prices are ad-hoc prices, i.e. for paying without a contract, and include VAT. Prices that are known only for another way of paying are marked as [approximate](#approximate-prices).

## Tiles

`x` and `y` are those of the usual Web Mercator map tiles, with `y` counted from the north. With `n = 2^zoom` and the position in radians:

```text
x = floor(n * (lon / pi + 1) / 2)
y = floor(n * (1 - asinh(tan(lat)) / pi) / 2)
```

- A result below 0 counts as 0, and one above `n - 1` as `n - 1`. This concerns only positions at longitude 180 or beyond about 85° north or south.
- A site is in exactly one `all` tile, determined by its published `lat` and `lon`.
- A site in a `fast` tile has the same record as in its `all` tile, including its slow classes. Only the values of `tariff` differ, because they are positions in the tariff list of the respective file.
- A site has no ID. The combination of `lat`, `lon` and `operator` (ignoring case) is unique within a layer.

## Conventions

- **Absent** means: the field is missing. `null` is never written; treat it as absent.
- **Prices** are integers in millionths of the currency unit: `490000` is 0.49.
- **Times of day** are minutes since local midnight at the site, 0 to 1440.
- **Moments** are UTC, written as `2026-12-25T03:10:00Z`.
- **Countries** are ISO 3166-1 alpha-2 codes, **currencies** ISO 4217 codes, **time zones** IANA names.
- The order of `tariffs`, of `classes` and of the `places` near chargers has a meaning, which is given below. The order of all other lists has none.

## Tile file

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `schema` | integer | Version of this format | Never |
| `timeZone` | string | Time zone of all sites that state none | Never |
| `tariffs` | list of tariffs | Referred to by position, the first is 0. Can be empty | Never |
| `sites` | list of sites | At least one | Never |

### Site

One operator at one position.

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `lat`, `lon` | number | Position in degrees, WGS 84, at most 5 decimals | Never |
| `country` | string | Country in which the site is located | Never |
| `timeZone` | string | Time zone of the site | `timeZone` of the file |
| `operator` | string | Name of the operator, or its code if the source gives no name | Unknown |
| `name` | string | Name of the site. Characters that the source broke are repaired where that is certain; `�` stands for one that is lost in the source | Unknown |
| `classes` | list of power classes | At least one. The most powerful comes first, those of unknown power last | Never |

### Power class

Points that have power, current, tariff and source in common. Several classes of a site can have the same power, for example if their prices differ.

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `kw` | number | Maximum power of each point in kW, above 0, at most one decimal | Unknown |
| `current` | string | `AC` or `DC` | Unknown |
| `points` | integer | Number of charging points, at least 1 | Never |
| `tariff` | integer | Position in `tariffs` of this file | **No price is known** |
| `source` | string | Key in `sources` of `index.json` | Never |
| `updated` | string | Moment at which the source last changed or confirmed the data; the oldest one of the points | Unknown; use `updated` of the source |
| `ids` | list of strings | IDs of the points for the live status, see below | No ID is known |

**Speed**: a class is *fast* if `kw` is 50 or more. Every other class is *slow*, including 22 to 50 kW and unknown power.

### Tariff

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `currency` | string | Currency of all prices and fees of the tariff | Never |
| `prices` | list of prices | Prices per kWh, at least one | Never |
| `fees` | list of fees | Fees in addition to the price per kWh | No fee is known |
| `approximate` | string | Why the prices and fees are only [approximate](#approximate-prices) | They are what paying on the spot costs |

### Approximate prices

A tariff with `approximate` holds prices that are known only for another way of paying. A client should show them as approximate, for example "≈ 0.49?".

| `approximate` | Meaning |
|---|---|
| `card` | Price for the operator's own charging card. Paying on the spot can cost a different amount |
| `roaming` | Probably includes a surcharge for charging cards of other providers |

A client treats any other value as approximate without a known reason; the rest of the tariff stays usable. Power classes never combine points with approximate and exact prices.

### Price

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `price` | integer | Price per kWh, above 0 | Never |
| `days`, `start`, `end`, `validFrom`, `validUntil` | | When the price applies, see [Window](#window) | See there |

- At any moment at most one price of a tariff applies.
- If none applies, **the price is unknown at that moment**. It is not zero, and no other price of the tariff may be used instead.

### Fee

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `kind` | string | See the table below | Never |
| `price` | integer | Amount, 0 or more | Never |
| `after` | integer | Minutes since the start of the session from which the fee applies. Always absent for `start` and `minimum` | 0 |
| `step` | integer | The time is billed in started blocks of this many minutes, at least 2. `price` is still the amount per minute, so with `step` 15 each started quarter of an hour costs 15 times `price`. Always absent for `start` and `minimum` | 1 |
| `days`, `start`, `end`, `validFrom`, `validUntil` | | When the fee applies, see [Window](#window) | See there |

| `kind` | Charged |
|---|---|
| `start` | Once per session |
| `minimum` | Not in addition: if energy and all other fees together cost less than this amount, the session costs this amount |
| `minute` | For each minute of the session, whether the car is charging or not. With `after` above 0 this is a blocking fee |
| `charging` | For each minute in which the car is charging |
| `idle` | For each minute in which the car is connected but not charging |

- Several fees of different kinds can apply at the same time. They are added, except `minimum`.
- Of several fees of the **same** kind whose windows contain the moment, only the one with the highest `after` that has been reached applies. It replaces the others and is not added to them. A `price` of 0 therefore ends the fee before it.
- A fee applies only within its window, like a price. A blocking fee can for example apply only on weekdays in the daytime, or only until a certain date.
- `after` counts from the start of the session for every kind, also for `idle`: the fee is due for minutes without charging that come after this minute of the session. This is how the sources define it. The texts of some operators, however, say "after the end of charging" for the same fee. Clients should therefore use a wording that fits both, for example "when not charging, after 60 min".
- If the price per kWh is unknown at a moment, the fees at that moment are unknown as well and are not listed.

### Window

Prices and fees contain these fields directly. All of them must be met.

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `days` | integer, 1 to 127 | Weekdays as a sum: Monday 1, Tuesday 2, Wednesday 4, Thursday 8, Friday 16, Saturday 32, Sunday 64 | 127, every day |
| `start` | integer, 0 to 1439 | First minute | 0 |
| `end` | integer, 1 to 1440 | The minute after the last one; always greater than `start` | 1440 |
| `validFrom` | string | First moment | Already valid |
| `validUntil` | string | The moment after the last one | No known end |

Weekday and time are those of the calendar in the site's time zone. A window never crosses midnight: a price from Monday 22:00 to Tuesday 06:00 is written as two entries, one for Monday from 1320 and one for Tuesday until 360.

### Example

`all/10/544/355.json` with three invented sites. The first has fast points with a price that is higher on weekdays from 08:00 to 20:00, and slow points with a starting fee and a blocking fee after four hours that applies in the daytime. The second has no known price. The third costs at least 1.00 per session, 0.05 per minute while charging, and 0.20 per minute while not charging after half an hour, billed in blocks of 15 minutes; this price is that of the operator's charging card and therefore approximate. The published files contain no line breaks or indentation.

```json
{
  "schema": 1,
  "timeZone": "Europe/Berlin",
  "tariffs": [
    {
      "currency": "EUR",
      "prices": [
        {"price": 590000, "days": 31, "end": 480},
        {"price": 590000, "days": 96},
        {"price": 690000, "days": 31, "start": 480, "end": 1200},
        {"price": 590000, "days": 31, "start": 1200}
      ]
    },
    {
      "currency": "EUR",
      "prices": [{"price": 490000}],
      "fees": [
        {"kind": "start", "price": 350000},
        {"kind": "minute", "price": 100000, "after": 240, "start": 480, "end": 1200}
      ]
    },
    {
      "currency": "EUR",
      "prices": [{"price": 550000}],
      "fees": [
        {"kind": "minimum", "price": 1000000},
        {"kind": "charging", "price": 50000},
        {"kind": "idle", "price": 200000, "after": 30, "step": 15}
      ],
      "approximate": "card"
    }
  ],
  "sites": [
    {
      "lat": 48.1351,
      "lon": 11.582,
      "country": "DE",
      "operator": "Example Energie",
      "name": "Marktplatz",
      "classes": [
        {
          "kw": 150,
          "current": "DC",
          "points": 2,
          "tariff": 0,
          "source": "ocpdb/example",
          "updated": "2026-12-24T22:15:00Z",
          "ids": ["DE*EXA*E100*1", "DE*EXA*E100*2"]
        },
        {
          "kw": 22,
          "current": "AC",
          "points": 1,
          "tariff": 1,
          "source": "ocpdb/example",
          "updated": "2026-12-24T22:15:00Z",
          "ids": ["DE*EXA*E200*1"]
        }
      ]
    },
    {
      "lat": 48.14012,
      "lon": 11.55811,
      "country": "DE",
      "operator": "Beispielwerke",
      "classes": [{"points": 2, "source": "ocpdb/example"}]
    },
    {
      "lat": 48.15,
      "lon": 11.6,
      "country": "DE",
      "operator": "Musterstrom",
      "classes": [{"kw": 11, "points": 1, "tariff": 2, "source": "ocpdb/example"}]
    }
  ]
}
```

`fast/6/34/22.json` contains only the first site, because the others have no priced fast class:

```json
{
  "schema": 1,
  "timeZone": "Europe/Berlin",
  "tariffs": [
    {
      "currency": "EUR",
      "prices": [
        {"price": 590000, "days": 31, "end": 480},
        {"price": 590000, "days": 96},
        {"price": 690000, "days": 31, "start": 480, "end": 1200},
        {"price": 590000, "days": 31, "start": 1200}
      ]
    },
    {
      "currency": "EUR",
      "prices": [{"price": 490000}],
      "fees": [
        {"kind": "start", "price": 350000},
        {"kind": "minute", "price": 100000, "after": 240, "start": 480, "end": 1200}
      ]
    }
  ],
  "sites": [
    {
      "lat": 48.1351,
      "lon": 11.582,
      "country": "DE",
      "operator": "Example Energie",
      "name": "Marktplatz",
      "classes": [
        {
          "kw": 150,
          "current": "DC",
          "points": 2,
          "tariff": 0,
          "source": "ocpdb/example",
          "updated": "2026-12-24T22:15:00Z",
          "ids": ["DE*EXA*E100*1", "DE*EXA*E100*2"]
        },
        {
          "kw": 22,
          "current": "AC",
          "points": 1,
          "tariff": 1,
          "source": "ocpdb/example",
          "updated": "2026-12-24T22:15:00Z",
          "ids": ["DE*EXA*E200*1"]
        }
      ]
    }
  ]
}
```

## `index.json`

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `schema` | integer | Version of this format; the same in all files | Never |
| `created` | string | Moment at which the dataset was created | Never |
| `licence` | string | SPDX identifier of the dataset's licence | Never |
| `licenceUrl` | string | Text of that licence | No link is known |
| `sites` | integer | Number of sites in all `all` tiles together | Never |
| `tiles` | object | Path of each existing tile file, and the hash of its content | Never |
| `sources` | object | Key of each source that occurs in the tiles, and its description | Never |

- **Hash**: the first 16 hexadecimal digits, in lower case, of the SHA-256 of the uncompressed file. A stored tile with the same hash is still up to date.
- **No entry** in `tiles` means that the area contains no site of this layer. Such a file does not exist and need not be requested.

### Source

The key is `<source>`, or `<source>/<part>` for a source that collects the data of several providers. The part before the first slash decides which interface gives the live status.

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `name` | string | Name to be shown | Never |
| `credit` | string | Credit that must be shown | Never |
| `licence` | string | Name or SPDX identifier of the licence | Never |
| `licenceUrl` | string | Text or statement of the terms | No link is known |
| `changes` | string | Note in English that and how the data was changed. Must be shown or linked together with the credit | Never |
| `url` | string | Page of the source or its dataset, an `https` address | No link is known |
| `updated` | string | Date that the source states for its data, or else the time of retrieval, [by source](#meaning-of-updated). It stays unchanged while an earlier result is used again | Never |
| `points` | integer | Charging points from this source | Never |
| `pricedPoints` | integer | Those among them with a tariff | Never |

### Meaning of `updated`

| Source | `updated` |
|---|---|
| `qualicharge` | The newest date in the source's own files: `date_maj` of a point (a date, taken as midnight in Paris) or the last update of a tariff. Dates after the run do not count. Without a usable date, the time of retrieval |
| `ndw`, `ocpdb/…`, `sfoe` | Time of retrieval |
| `charging_export/…`, `charging_export_de/…` | Time at which the export was generated, as it states |
| `fintraffic` | Time that the source states for its files, the older one of the two |
| `tii`, `vialietuva` | The newest `last_updated` of any entry in the source's files, as they state no time of their own. For `vialietuva`, dates more than a day after the run do not count |
| `bnetza` | Day of the last update of the register, as the file or its name states it, at midnight in Germany |
| `osm`, `osm_cz` | State of OpenStreetMap to which the answer of the server refers, the oldest one of its parts |

Prices expire by the time of the last successful run of their source, not by `updated`.

### Example

```json
{
  "schema": 1,
  "created": "2026-12-25T03:10:00Z",
  "licence": "ODbL-1.0",
  "licenceUrl": "https://opendatacommons.org/licenses/odbl/1-0/",
  "sites": 3,
  "tiles": {
    "all/10/544/355.json": "5f0c1d7a92be4438",
    "fast/6/34/22.json": "c83a60e1b7f52d09"
  },
  "sources": {
    "ocpdb/example": {
      "name": "Example Energie via OCPDB",
      "credit": "Example Energie, MobiData BW",
      "licence": "CC-BY-4.0",
      "licenceUrl": "https://creativecommons.org/licenses/by/4.0/",
      "changes": "Converted to another format and combined with other sources. Prices were converted to include VAT; unclear prices, duplicates and Tesla sites were left out.",
      "url": "https://example.org/dataset",
      "updated": "2026-12-25T02:40:00Z",
      "points": 6,
      "pricedPoints": 4
    }
  }
}
```

## Places near Tesla Superchargers (`amenities.json`)

One file with places near Tesla Superchargers in Europe, the Canary Islands and Madeira, renewed weekly. All its data is from OpenStreetMap; no data of Tesla is used. It is a separate database under ODbL 1.0, and `index.json` does not list it.

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `schema` | integer | Version of the format of this file, independent of that of the dataset | Never |
| `created` | string | Moment at which the file was created | Never |
| `licence` | string | SPDX identifier of the licence | Never |
| `licenceUrl` | string | Text of that licence | Never |
| `attribution` | string | Credit that must be shown | Never |
| `sites` | list of sites | Positions of Superchargers | Never |

### Site

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `lat`, `lon` | number | Position of the Supercharger in degrees, WGS 84, at most 5 decimals | Never |
| `places` | list of places | Ordered by category, in the order of the table below, then by distance. Empty if nothing is mapped, which does not mean that nothing is there | Never |

### Place

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `category` | string | See the table below | Never |
| `name` | string | Name of the place | Not mapped |
| `distance` | integer | Straight line from the position to the centre of the place in whole metres, 0 to 200 | Never |
| `hours` | string | Opening hours, the full `opening_hours` value of OpenStreetMap | Not mapped |
| `access` | string | Only `customers`: the place is for customers | Not mapped |

| `category` | Places in OpenStreetMap |
|---|---|
| `food` | `amenity=restaurant`, `fast_food` or `cafe` |
| `supermarket` | `shop=supermarket` |
| `shop` | Bakery or kiosk: `shop=bakery`, `convenience` or `kiosk` |
| `toilets` | `amenity=toilets`, or any place with `toilets=yes`. Not if `access`, or `toilets:access` for a place with `toilets=yes`, is `private` or `no` |
| `fuel` | `amenity=fuel` |

A site has up to 3 places per category, the nearest within 200 m. A place can be in several categories.

### Example

An invented file. The published file can differ in its line breaks and indentation.

```json
{
  "schema": 1,
  "created": "2026-12-27T03:10:00Z",
  "licence": "ODbL-1.0",
  "licenceUrl": "https://opendatacommons.org/licenses/odbl/1-0/",
  "attribution": "© OpenStreetMap contributors",
  "sites": [
    {
      "lat": 48.1351,
      "lon": 11.582,
      "places": [
        {"category": "food", "name": "Example", "distance": 120, "hours": "Mo-Fr 08:00-18:00"},
        {"category": "toilets", "distance": 45, "access": "customers"}
      ]
    }
  ]
}
```

### Reading

- Ignore unknown fields.
- Skip a place of an unknown category.
- If `schema` is not the known one, treat the file as unreadable.
- The file can be missing.
- Show the credit of `attribution`.

## Places near other DC chargers (`amenities/`)

Places near the DC chargers of other operators than Tesla, in files by map area, renewed weekly. It is a separate database under ODbL 1.0 with places from OpenStreetMap only. The `index.json` of the prices does not list it, and it is independent of `amenities.json`.

| Path | Content |
|---|---|
| `amenities/index.json` | Existing tiles with their hashes, time, licence and credit |
| `amenities/10/<x>/<y>.json` | Every site in this map tile, with `x` and `y` as for the [tiles](#tiles) of `all/10` |

A site is one position, whatever the number of operators there. The positions are:

- in the countries of the main dataset, those of its sites with DC charging, i.e. with at least one power class whose `current` is `DC`, or whose `current` is absent and whose `kw` is 50 or more
- in Switzerland and Liechtenstein, those of all charging stations in OpenStreetMap, also those with only AC. No data of `sfoe/` is used

Of positions closer than 30 m to each other one is kept, so a charger can be a little away from its site here.

### Index

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `schema` | integer | Version of the format of the files below `amenities/`, independent of that of the dataset and of `amenities.json` | Never |
| `created` | string | Moment at which the files were created | Never |
| `licence` | string | SPDX identifier of the licence | Never |
| `licenceUrl` | string | Text of that licence | Never |
| `attribution` | string | Credit that must be shown | Never |
| `sites` | integer | Number of sites in all tiles together | Never |
| `places` | integer | Number of places in all tiles together | Never |
| `mappedStations` | integer | Number of positions that were found in Switzerland and Liechtenstein. For the next run, not for clients | Never |
| `tiles` | object | Path of each existing tile file, relative to `amenities/`, and the hash of its content, made as in the [index of the dataset](#indexjson) | Never |

An area without an entry in `tiles` has no site, and its file does not exist.

### Tile

| Field | Type | Meaning | If absent |
|---|---|---|---|
| `schema` | integer | The same as in the index | Never |
| `sites` | list of sites | At least one. Each has the fields of a [site in `amenities.json`](#site-1), and its places have the same categories, limits and order | Never |

### Example by map area

An invented `amenities/index.json`, and below it its only tile, `amenities/10/544/355.json`. The published files contain no line breaks or indentation.

```json
{
  "schema": 1,
  "created": "2026-12-28T03:10:00Z",
  "licence": "ODbL-1.0",
  "licenceUrl": "https://opendatacommons.org/licenses/odbl/1-0/",
  "attribution": "© OpenStreetMap contributors",
  "sites": 2,
  "places": 2,
  "mappedStations": 0,
  "tiles": {
    "10/544/355.json": "41e0e14d57c76c26"
  }
}
```

```json
{
  "schema": 1,
  "sites": [
    {
      "lat": 48.1351,
      "lon": 11.582,
      "places": [
        {"category": "food", "name": "Example", "distance": 120, "hours": "Mo-Fr 08:00-18:00"},
        {"category": "toilets", "distance": 45, "access": "customers"}
      ]
    },
    {"lat": 48.14012, "lon": 11.55811, "places": []}
  ]
}
```

### Reading by map area

- The rules for [`amenities.json`](#reading) apply to these files as well. If the index is missing or unreadable, there are no such places.
- For a charger, use the nearest site within 50 m, in Switzerland and Liechtenstein within 100 m. It can be in a neighbouring tile.
- If there is none, nothing is known about the surroundings, for example because the charger is new. That is different from a site with empty `places`, near which nothing is mapped.
- A tile can be newer or older than the index just after a publication. If its hash differs from the index, it can be used, but the index should be loaded again.

## Rules for clients

These rules are for the dataset. Those for the places near chargers are above, [for `amenities.json`](#reading) and [for `amenities/`](#reading-by-map-area).

**Reading**

- Ignore unknown fields.
- If `schema` is higher than the known one, do not use the file. It is raised whenever a client for the earlier version could show a wrong price, for example for a new kind of condition. New optional fields that cannot do so are added without raising it.
- If any part of a tariff is unreadable, including an unknown `kind` of fee, treat the whole tariff as absent: the remaining parts could give a wrong price. The same applies if `tariff` is not a position in `tariffs`, or if the time zone is unknown.
- If a site has no usable position, skip it. If another field has an unusable value, treat it as absent.
- A tile can be newer or older than the index just after a publication. If its hash differs from the index, it can be used, but the index should be loaded again.

**Price at a moment**

1. Drop all entries of `prices` whose `validFrom` is later than the moment or whose `validUntil` is not later than it.
2. Convert the moment to weekday and minute in the site's time zone.
3. The entry whose `days` contain the weekday and for which `start <= minute < end` gives the price. If there is none, the price is unknown.

Step 1 comes first because entries with different validity can cover the same weekday and minute. After it, no two entries overlap.

**Fees at a moment**

`minute` is here the number of minutes since the start of the session.

1. Drop all entries of `fees` whose window does not contain the moment, with the same steps as for prices.
2. For each `kind`, drop the entries whose `after` is higher than `minute`, and take the one with the highest `after` among the rest. If none is left, there is no such fee.
3. A fee found this way with `price` 0 means that there is no longer such a fee.

For example, `minute` fees of 100000 with `after` 60 and of 0 with `after` 260 mean: free for one hour, then 0.10 per minute, and free again from minute 260.

**Fees beside the price**

A fee is due in every session, and should be recognisable beside the price (for example as "+"), if it applies at the moment and is above 0 and one of these:

- `start`
- `minute` or `charging` with `after` 0 (absent)

All others belong in the details: `minute` and `charging` with a higher `after` (blocking fees) and `idle` can be avoided, and `minimum` matters only for very short sessions.

**Live status**

`ids` are written as in the source's own live status. Those of the sources `ocpdb/…` are the IDs that the data provider gave the points (`original_uid` in OCPDB), or OCPDB's own ID (`uid`) where there is none; they need not be EVSE IDs. Such an ID can occur in several sources and more than once in one, so look it up only among the points of the same source. Those of the source `sfoe` have the form `country/party/location/uid`; the app uses it to ask for the live status, so it does not change without a new schema version. Before comparing, remove everything except ASCII letters and digits on both sides and ignore case. The number of IDs can be lower than `points`.
