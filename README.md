# ev-price-data

Turns public data about charging stations into a dataset of ad-hoc prices, i.e. prices for paying without a contract. The dataset consists of small static files by map area, so that an app loads only what it shows.

- Prices include VAT. An uncertain, implausible or contradictory price is published as unknown.
- Tesla sites are not included.

**Status**: the site model, the price rules, the writer of the files and the adapters for France and the Netherlands exist. Further adapters, the complete run and the publication are still missing.

## Layout

| Path | Content |
|---|---|
| `ev_price_data/model.py` | What a source adapter delivers, and the published site |
| `ev_price_data/prices.py` | Price rules |
| `ev_price_data/vat.py` | VAT rates, and how to read prices that state neither gross nor net |
| `ev_price_data/sites.py` | Combines charging points into sites |
| `ev_price_data/tesla.py` | Removes the points operated by Tesla |
| `ev_price_data/duplicates.py` | Makes sure that a charger from several sources is published once |
| `ev_price_data/tiles.py` | Writes sites as records of a tile file |
| `ev_price_data/dataset.py` | Writes all files: the tiles by map area and `index.json` with the credits |
| `ev_price_data/sources/` | One adapter per source |
| `docs/format.md` | The published files, for authors of clients |
| `tests/` | Unit tests with hand-written data |

## Order of the steps

1. Read the points of all sources, the preferred source first.
2. `without_tesla`: decides by operator name, party, EVSE ID and source, never by the name of the site.
3. `without_duplicates`: keeps each EVSE ID from the first source that contains it.
4. `build_sites`: combines the points into sites and determines their prices.
5. `without_covered_register_entries`: leaves out entries without a price if they come from a source marked as a register and a priced charger of the same speed is within 100 m.
6. `write_dataset`: writes into an empty or new directory. It never deletes or replaces a file. The same input always gives the same bytes.

## Tables with decisions

Where a source leaves something open, a table states how it is read, with the reasons.

| Table | Decides |
|---|---|
| `UNLABELLED_PRICES` in `vat.py` | Whether prices without a label are gross or net. Without an entry they are unknown |
| `EXCLUDED_SUB_SOURCES` in `vat.py` | Which data providers' prices are not used at all |
| `REGULAR_TARIFFS_IN_USE` in `prices.py` | At which operators the OCPI type `REGULAR` applies without a contract. At all others it is not used |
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
