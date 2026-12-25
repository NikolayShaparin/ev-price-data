# ev-price-data

Turns public data about charging stations into a dataset of ad-hoc prices, i.e. prices for paying without a contract. The dataset consists of small static files by map area, so that an app loads only what it shows.

- Prices include VAT. An uncertain, implausible or contradictory price is published as unknown.
- A price that is known only for another way of paying is published as approximate, with the reason, for the listed operators only.
- Tesla sites are not included.

**Status**: the site model, price rules, file writer, safeguards, exchange-rate loader, adapters for France, the Netherlands, Germany, Belgium, Switzerland (separate dataset outside ODbL) and Italy (locations only via OpenStreetMap), daily runner, and GitHub Pages workflow exist.

## Layout

| Path | Content |
|---|---|
| `ev_price_data/model.py` | What a source adapter delivers, and the published site |
| `ev_price_data/prices.py` | Price rules |
| `ev_price_data/vat.py` | VAT rates, and how to read prices that state neither gross nor net |
| `ev_price_data/ocpi.py` | Shared OCPI parsing helpers |
| `ev_price_data/sites.py` | Combines charging points into sites |
| `ev_price_data/tesla.py` | Removes the points operated by Tesla |
| `ev_price_data/duplicates.py` | Makes sure that a charger from several sources is published once |
| `ev_price_data/tiles.py` | Writes sites as records of a tile file |
| `ev_price_data/dataset.py` | Writes all files: the tiles by map area and `index.json` with the credits |
| `ev_price_data/history.py` | Keeps the last good result of each source, and decides when it replaces a new one |
| `ev_price_data/checks.py` | Checks a written dataset before it is published |
| `ev_price_data/download.py` | HTTP download helper with timeout and validation |
| `ev_price_data/exchange_rates.py` | Loads ECB daily exchange rates |
| `ev_price_data/run.py` | Runs the complete daily pipeline for the ODbL and SFOE datasets |
| `ev_price_data/sources/` | One adapter per source (`france`, `netherlands`, `germany`, `belgium`, `switzerland`, `italy`) |
| `.github/workflows/daily.yml` | Daily GitHub Actions build, GitHub Pages deploy, and monthly status commit |
| `docs/format.md` | The published files, for authors of clients |
| `tests/` | Unit tests with hand-written data |

## Order of the steps

For each source, on its own, so that the failure of one does not affect another:

1. Read its points.
2. `without_tesla`: decides by operator name, party, EVSE ID and source, never by the name of the site.
3. Count its sites and its points with a price.
4. `history.load`, then `history.choose` with the new result, or without one if reading failed. It returns the points to use, the time of their data, the reason for the log, and the history to save. A history that cannot be loaded counts as none.
5. `history.save`.

Then with the points of all sources, the preferred source first:

6. `without_tesla` again, because a result of an earlier run can be older than the rule.
7. `without_duplicates`: keeps each EVSE ID from the first source that contains it.
8. `build_sites`: combines the points into sites and determines their prices.
9. `without_covered_register_entries`: leaves out entries without a price if they come from a source marked as a register and a priced charger of the same speed is within 100 m.
10. `write_dataset`: writes into an empty or new directory. It never deletes or replaces a file. The same input always gives the same bytes.
11. `check_dataset`: if it reports an error, nothing is published.

The history files are published with the dataset, and `check_dataset` is told their paths. A source without a usable new result keeps its last good one with its data time. After 14 days its chargers stay, without prices. The rules, also for a source that has become smaller for good, are described in `history.py`.

## Price rules

`prices.py` describes them in detail. Some of them accept a small inaccuracy or correct what a source states:

- **Energy steps**: rounding the energy up in steps of up to 1 kWh is ignored. A larger step makes the price unknown.
- **Limit of 24 hours**: a price per kWh that is limited to the first 24 hours of a session or longer counts as unlimited.
- **Fee of 0 before a later fee**: some operators list 0 from the start of the session and then a fee from a later minute. The 0 ends where that fee starts.
- **VAT by operator**: how amounts without a label are read, and where an operator's amounts are not read as its source's format defines them, is decided per operator in the tables below.
- **Approximate prices**: at a point of a listed operator, the price is marked as approximate unless an ad-hoc tariff is valid. All other rules apply unchanged.

## Tables with decisions

Where a source leaves something open, a table states how it is read, with the reasons.

| Table | Decides |
|---|---|
| `UNLABELLED_PRICES` in `vat.py` | Whether prices without a label are gross or net. Without an entry they are unknown |
| `EXCLUDED_SUB_SOURCES` in `vat.py` | Which data providers' prices are not used at all |
| `VAT_READINGS` in `sources/netherlands.py` | Which Dutch operators' amounts are not read as OCPI defines them |
| `VAT_READINGS` in `sources/switzerland.py` | Which Swiss operators' amounts are not read as `tax_included` says |
| `APPROXIMATE_PRICES` in `prices.py` | Whose prices are published as approximate: Vattenfall InCharge (`NL*NUO`, price of its charging card) and E-Flux by Road (`NL*EFL`, probably with a roaming surcharge) |
| `REGULAR_TARIFFS_IN_USE` in `prices.py` | At which operators the OCPI type `REGULAR` applies without a contract: Fastned in Switzerland (`CH*FAS`). At all others it is not used |
| `MAX_EUR_PER_FEE` in `prices.py` | Above which amount a fee is taken for an error |
| `_FURTHER_WORDS` in `tesla.py` | Which words can follow "Tesla" in the name of an operator that is Tesla. Unrelated companies have this name as well |
| `_REPEATS_WITHOUT_CHANGE` in `sources/france.py` | Which operators publish old tariffs again although newer fees apply |

## Tests

Python 3.13 or later, without further packages. Only on Windows, `pip install tzdata` is needed for the time zones.

```sh
python -m unittest
```

## Licences

Code: [MIT](LICENSE). Dataset: [ODbL 1.0](LICENSE-DATA.md), with the credits of its sources.
