# ev-price-data

Turns public data about charging stations into a dataset of ad-hoc prices, i.e. prices for paying without a contract. The dataset consists of small static files by map area, so that an app loads only what it shows.

- Prices include VAT. An uncertain, implausible or contradictory price is published as unknown.
- A price that is known only for another way of paying is published as approximate, with the reason, for the listed operators only.
- Tesla sites are not included.

**Status**: the site model, price rules, file writer, safeguards, exchange-rate loader, adapters for France, the Netherlands, Germany, Belgium, Switzerland (separate dataset outside ODbL) and Italy (locations only via OpenStreetMap), daily runner, GitHub Pages workflow, and the builder and workflow for the live status of France exist.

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
| `ev_price_data/progress.py` | Log lines, the summary table, and the check run that shows the progress |
| `ev_price_data/sources/` | One adapter per source (`france`, `netherlands`, `germany`, `belgium`, `switzerland`, `italy`) |
| `ev_price_data/status_fr.py` | Builds the live status of the chargers in France |
| `.github/workflows/daily.yml` | Daily GitHub Actions build, GitHub Pages deploy, and monthly status commit |
| `.github/workflows/status-fr.yml` | Publishes the live status of France |
| `trigger/` | Starts the two workflows on time from an own server, see [its README](trigger/README.md) |
| `docs/format.md` | The published files, for authors of clients |
| `tests/` | Unit tests with hand-written data |

## Order of the steps

For each source, on its own, so that the failure of one does not affect another. The sources of a dataset are read (steps 1 to 3) at the same time, and steps 4 and 5 follow in the order of the sources:

1. Read its points.
2. `without_tesla`: decides by operator name, party, EVSE ID and source, never by the name of the site.
3. Count its sites and its points with a price.
4. `history.choose` with the history and the new result, or without one if reading failed. It returns the points to use, the time of their data, the reason for the log, and the history to save.
5. `history.save`.

Then with the points of all sources, the preferred source first:

6. `without_tesla` again, because a result of an earlier run can be older than the rule.
7. `without_duplicates`: keeps each EVSE ID from the first source that contains it.
8. `build_sites`: combines the points into sites and determines their prices.
9. `without_covered_register_entries`: leaves out entries without a price if they come from a source marked as a register and a priced charger of the same speed is within 100 m.
10. `write_dataset`: writes into an empty or new directory. It never deletes or replaces a file. The same input always gives the same bytes.
11. `check_dataset`: if it reports an error, nothing is published.

The history files are published with the dataset, and `check_dataset` is told their paths. A source without a usable new result keeps its last good one with its data time. After 14 days its chargers stay, without prices. The rules, also for a source that has become smaller for good, are described in `history.py`.

## The published state

Each run reads `index.json` and the histories of the run before from the published files, before it reads any source. Points of a part that is no longer enabled are removed from a history, and the German rules for positions and prices are applied to it again. So a withdrawn price does not return with an old result, and a stricter rule does not count as a drop of the source.

- A file that does not exist (status 404) means that there is none. Any other failure to download it ends the run, and the published version stays.
- If the index lists a source whose history is missing or unusable, the run goes on only with a new result of that source that is at most 30% below what the index states. To publish anyway, accept a drop of the source (`accept_drop` of the workflow, `--accept-drop` of the runner). All points that the index states for it can then be lost.
- The Swiss dataset in `sfoe/` never ends the run for the other one. If it cannot be built or fails its checks, it is left out with a warning, and its history is kept if there is a usable one. A damaged index of it is ignored. Only if the download of its published state fails, other than with status 404, and there is also no new Swiss result does the run end, as going on would lose that state.
- If today's exchange rates cannot be loaded, those published by an earlier run are used, if they are at most 30 days old. They only decide whether a price is plausible.

Every source that is missing, reused or expired is shown as a warning of the workflow run, and so are German prices that differ from the confirmed ones. If a source other than the Swiss one is missing, the rest is published, and the last step then fails and names it. Italy, San Marino and Vatican City are read with one query to the Overpass server of [Private.coffee](https://overpass.private.coffee/), which is told the address of this repository as contact; all other downloads send a generic User-Agent. No other server stands in for it: the query is repeated at most once, and then the history is used. The download for Germany pauses 5 seconds between pages. After a block (status 429) it waits as long as the server says. If the server does not say, it waits 1, 2, 5, 10 and then 20 minutes for blocks in a row. The download gives up after 4 hours, or if the server asks for a pause of more than an hour, and the history of Germany is then used.

## Checking a running build

GitHub does not show the log of a running job through `gh`. The build therefore writes its progress to a check run named `Dataset progress`. It updates it at most every 30 seconds, and at least every 2 minutes.

Find the run:

```sh
gh run list --workflow daily.yml --limit 5
```

Read its progress. Replace `RUN_ID` with the ID from the list:

```sh
sha=$(gh run view RUN_ID --json headSha --jq .headSha)
gh api "repos/{owner}/{repo}/commits/$sha/check-runs?check_name=Dataset%20progress&filter=all&per_page=100" --jq '.check_runs[] | select(.external_id == "RUN_ID") | .output.title, .output.summary'
```

In PowerShell 7, set the variable in this way, and then use the same `gh api` command:

```powershell
$sha = gh run view RUN_ID --json headSha --jq .headSha
```

The text starts with the time of the last update. If that time is more than a few minutes old and the check run is not completed, the run hangs, or the updates fail. The log says so once if they fail.

After the run has ended, read the whole log. The summary table is also on the page of the run.

```sh
gh run view RUN_ID --log
```

A block by the German server is not a fault. Its log line looks like this:

```
... [ocpdb] page 7, locations datex2_enbw offset 1000: HTTP 429, Retry-After not sent, ...; waiting 60 s, next attempt at 2026-12-26 04:10:00 UTC
```

The download goes on at the stated time. A line with `giving up` means that Germany is taken from its history.

## Price rules

`prices.py` describes them in detail. Some of them accept a small inaccuracy or correct what a source states:

- **Energy steps**: rounding the energy up in steps of up to 1 kWh is ignored. A larger step makes the price unknown.
- **Limit of 24 hours**: a price per kWh that is limited to the first 24 hours of a session or longer counts as unlimited.
- **Fee of 0 before a later fee**: some operators list 0 from the start of the session and then a fee from a later minute. The 0 ends where that fee starts.
- **Fee of 0 after a later-starting fee (Germany)**: where a fee per minute is followed by a 0 from a later minute, the source does not say whether the fee stops there. It is published as continuing, so the cost shown can be higher than the real one, but not lower. A 0 from the same minute as the fee, or fees of different amounts, leave the price unknown.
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
| `_CONFIRMED_PRICES` in `sources/germany.py` | Which prices of Eco-Movement in Germany are used: only those equal to the price that the operator itself publishes for paying without a contract. Where the source is up to 1 ct lower, the price of the operator is published. All others are unknown, also those of ORLEN, whose minimum per session is missing in the source. The price of IONITY is published although its page mentions a blocking fee from 0.10 EUR/min after 60 minutes that the source lacks and that may not apply in Germany; the app says so. The log counts, per operator, the prices that differ from the table, which then needs a new check |
| `_DOUBTED_PRICES` in `sources/germany.py` | Which operators' prices are unknown in the German sources other than Eco-Movement, among them EWE Go, whose own pages contradict each other |
| `_ANNOUNCED_CHANGES` in `sources/germany.py` | Which old prices in the German sources other than Eco-Movement end on an announced day: those of Stadtwerke Stuttgart (AC 0.49, DC 0.59) on 2027-01-01. Other amounts from the source are used as usual |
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

Code: [MIT](LICENSE). Dataset: [ODbL 1.0](LICENSE-DATA.md), with the credits of its sources. The Swiss data in `sfoe/` is not under ODbL, and CC BY 4.0 records stay under CC BY 4.0; see [LICENSE-DATA.md](LICENSE-DATA.md).
