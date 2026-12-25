# ev-price-data

Turns public data about charging stations into a dataset of ad-hoc prices, i.e. prices for paying without a contract. The dataset consists of small static files by map area, so that an app loads only what it shows.

- Prices include VAT. An uncertain, implausible or contradictory price is published as unknown.
- Tesla sites are not included.

**Status**: the site model, the price rules, the file format and the adapter for France exist. Further adapters and the publication are still missing.

## Layout

| Path | Content |
|---|---|
| `ev_price_data/model.py` | What a source adapter delivers, and the published site |
| `ev_price_data/prices.py` | Price rules |
| `ev_price_data/vat.py` | VAT rates, and how to read prices that state neither gross nor net |
| `ev_price_data/sites.py` | Combines charging points into sites |
| `ev_price_data/tiles.py` | Writes sites as records of a tile file |
| `ev_price_data/sources/` | One adapter per source |
| `docs/format.md` | The published files, for authors of clients |
| `tests/` | Unit tests with hand-written data |

## Tables with decisions

Where a source leaves something open, a table states how it is read, with the reasons.

| Table | Decides |
|---|---|
| `UNLABELLED_PRICES` in `vat.py` | Whether prices without a label are gross or net. Without an entry they are unknown |
| `EXCLUDED_SUB_SOURCES` in `vat.py` | Which data providers' prices are not used at all |
| `REGULAR_TARIFFS_IN_USE` in `prices.py` | At which operators the OCPI type `REGULAR` applies without a contract. At all others it is not used |
| `MAX_EUR_PER_FEE` in `prices.py` | Above which amount a fee is taken for an error |
| `_REPEATS_WITHOUT_CHANGE` in `sources/france.py` | Which operators publish old tariffs again although newer fees apply |

## Tests

Python 3.13 or later, without further packages. Only on Windows, `pip install tzdata` is needed for the time zones.

```sh
python -m unittest
```

## Licences

Code: [MIT](LICENSE). Dataset: [ODbL 1.0](LICENSE-DATA.md), with the credits of its sources.
