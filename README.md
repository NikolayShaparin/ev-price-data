# ev-price-data

Turns public data about charging stations into a dataset of ad-hoc prices, i.e. prices for paying without a contract. The dataset consists of small static files by map area, so that an app loads only what it shows.

- Prices include VAT. An uncertain, implausible or contradictory price is published as unknown.
- A price that is known only for another way of paying is published as approximate, with the reason, for the listed operators only.
- Tesla sites are not included in the prices.
- A separate file, `amenities.json`, lists [places near Tesla Superchargers](#places-near-tesla-superchargers) from OpenStreetMap, without prices.
- The files below `amenities/` list [places near the DC chargers of other operators](#places-near-other-dc-chargers), by map area and also from OpenStreetMap.

**Status**: the site model, price rules, file writer, safeguards, exchange-rate loader, adapters for France, the Netherlands, Finland, Ireland, Lithuania, Germany (OCPDB, a backup export and the federal register), Belgium, Switzerland (separate dataset outside ODbL), Italy and Czechia (locations only via OpenStreetMap), daily runner, GitHub Pages workflow, the builder and workflow for the live status of France, the collectors and weekly workflow for the places near Tesla Superchargers and near other DC chargers exist.

## Layout

| Path | Content |
|---|---|
| `ev_price_data/model.py` | What a source adapter delivers, and the published site |
| `ev_price_data/prices.py` | Price rules |
| `ev_price_data/vat.py` | VAT rates, and how to read prices that state neither gross nor net |
| `ev_price_data/ocpi.py` | Shared OCPI parsing helpers |
| `ev_price_data/operators.py` | Prices only from a list of operators, for Ireland and Lithuania |
| `ev_price_data/sites.py` | Combines charging points into sites |
| `ev_price_data/tesla.py` | Removes the points operated by Tesla |
| `ev_price_data/duplicates.py` | Makes sure that a charger from several sources is published once |
| `ev_price_data/tiles.py` | Writes sites as records of a tile file |
| `ev_price_data/dataset.py` | Writes all files: the tiles by map area and `index.json` with the credits |
| `ev_price_data/history.py` | Keeps the last good result of each source or part of a source, and decides when it replaces a new one |
| `ev_price_data/checks.py` | Checks a written dataset before it is published |
| `ev_price_data/download.py` | HTTP download helper with timeout and validation |
| `ev_price_data/exchange_rates.py` | Loads ECB daily exchange rates |
| `ev_price_data/run.py` | Runs the complete daily pipeline for the ODbL and SFOE datasets |
| `ev_price_data/progress.py` | Log lines, the summary table, and the check run that shows the progress |
| `ev_price_data/sources/` | One adapter per source (`france`, `netherlands`, `finland`, `tii`, `vialietuva`, `germany`, `germany_export`, `bnetza`, `belgium`, `switzerland`, `italy`, `czechia`), the shared reader of OpenStreetMap, and the outline of Germany |
| `ev_price_data/status_fr.py` | Builds the live status of the chargers in France |
| `ev_price_data/amenities.py` | Collects the places near Tesla Superchargers |
| `ev_price_data/dc_positions.py` | Finds the positions of the ad-hoc chargers with DC |
| `ev_price_data/dc_amenities.py` | Collects the places near these positions, and checks the files |
| `ev_price_data/freshness.py` | Tells the weekly workflow which places were already collected this week |
| `.github/workflows/daily.yml` | Daily GitHub Actions build, GitHub Pages deploy, and monthly status commit |
| `.github/workflows/status-fr.yml` | Publishes the live status of France |
| `.github/workflows/amenities.yml` | Collects the places near Tesla Superchargers and near other DC chargers once a week |
| `trigger/` | Starts the three workflows on time from an own server, see [its README](trigger/README.md) |
| `docs/format.md` | The published files, for authors of clients |
| `tests/` | Unit tests with hand-written data |

## Order of the steps

For each source, on its own, so that the failure of one does not affect another. The sources of a dataset are read (steps 1 to 3) at the same time, except `osm_cz`, which follows `osm`, and steps 4 and 5 follow in the order of the sources. A source named with `--keep` is not read: steps 1 to 3 are left out, and step 4 takes its last good result.

1. Read its points.
2. `without_tesla`: decides by operator name, party, EVSE ID and source, never by the name of the site.
3. Count its sites and its points with a price.
4. `history.choose` with the history and the new result, or without one if reading failed. It returns the points to use, the time of their data, the reason for the log, and the history to save.
5. `history.save`.

Then with the points of all sources, the preferred source first, after the prices of Ladenetz were chosen (see [Germany](#germany)):

6. `without_tesla` again, because a result of an earlier run can be older than the rule.
7. `without_duplicates`: keeps each EVSE ID from the first source that contains it. The points of a result that has expired come after all others, so they hide no point of a less preferred source.
8. `build_sites`: combines the points into sites and determines their prices. The entries of the German register do not name a site that another source names.
9. `without_covered_register_entries`: leaves out entries without a price if they come from a source marked as a register and a priced charger of the same speed is within 100 m. An entry of the German register is also left out if the charger of another source there has no price. Speed means fast (from 50 kW) or not.
10. `write_dataset`: writes into an empty or new directory. It never deletes or replaces a file. The same input always gives the same bytes.
11. `check_dataset`: if it reports an error, nothing is published.

The history files are published with the dataset, and `check_dataset` is told their paths. A source without a usable new result keeps its last good one with its data time. After 14 days its chargers stay, without prices. A German charger may then be represented by its register entry or by another charger of the same speed within 100 m. The rules, also for a source that has become smaller for good, are described in `history.py`.

## Germany

There are three sources. Where two have the same charger, the first one in this list is used:

| Source | Content | If it cannot be read |
|---|---|---|
| `ocpdb` | [OCPDB of MobiData BW](https://mobidata-bw.de/dataset/e-ladesaulen), 9 data providers, with prices | Each provider keeps its last good result |
| `charging_export_de` | Backup for EnBW, with prices, and the choice of the price for e-clearing.net (Ladenetz): the [jeroentrappers/charging export](https://charging.appmire.be), which gets the data from the German access point Mobilithek | Each provider keeps its last good result |
| `bnetza` | [Charging register of the Bundesnetzagentur](https://www.bundesnetzagentur.de/DE/Fachthemen/ElektrizitaetundGas/E-Mobilitaet/Ladesaeulenkarte/start.html), updated about monthly, without prices | Its last good result is used |

All three are read every day, and the register is always shown, not only when something is missing. What the map shows:

- A charger that OCPDB and the export have is matched by its EVSE ID and published from OCPDB.
- An entry of the register is published only if no charger of the same speed from another source is within 100 m, with or without a price.
- While a provider of OCPDB is missing, its last good result is published, with prices for 14 days. After that its chargers have no price, and those of EnBW that the export has are published from the export, with its prices.
- Of EnBW without any result from OCPDB, the map shows what the export has. Where neither has a charger, the register shows it, without a price.

**Prices of Ladenetz**: in the feed of e-clearing.net, each charging point refers to one price of its station. OCPDB lists all prices of the station at each point, usually two, and drops the reference. The export follows it. So a point with several tariffs in OCPDB gets the one whose price per kWh, including VAT, equals that of the same EVSE ID in the export, within 0.001 EUR. All fees come from OCPDB. Without a match the price is unknown.

- The provider `mob-echs` of the export is only for this. It is read and has a history like the others, but its points are never published.
- The choice is made while the sources are combined. The histories keep all tariffs, so it is made anew in each run, also for older results.
- If the export or this provider is missing, its last good result is used for 14 days. After that the prices that depend on it are unknown. Points with one tariff keep theirs.
- The points of SWM have other IDs in the export (`CO_1`) than in OCPDB (`DELISECO1`). Only for them, the end of the ID is compared, and exactly one entry must have it, the same current, the same power (±2 kW) and a position within 100 m.
- Both sources state some fees per minute as 0 although the operator charges them, for example ESWE Versorgung and Stadtwerke Duisburg for long sessions. The prices are published, and the note on changes of the source says that a blocking fee can be missing.

Which providers of the export are used is decided in `FEEDS` in `sources/germany_export.py`, with their offers on Mobilithek. A provider whose offer names no licence or may need an approval cannot be entered.

The export does not state all terms of some fees, so those prices are unknown, see `sources/germany_export.py`. It counts as read only if its files match the sizes and checksums in its index and it is at most 3 days old. Of the register, a file that was visibly cut off is not used, a unit listed twice counts once, and entries whose coordinates have no decimal places are left out.

The data of OCPDB consists of 9 parts, one for each data provider, and that of the export of 2. Each part has a last good result of its own, in `history/ocpdb/<provider>.json.gz` or `history/charging_export_de/<provider>.json.gz`, and steps 3 to 5 are done for each part. Earlier versions saved one history of all providers, `history/ocpdb.json.gz` and `history/charging_export_de.json.gz`. A provider without a file of its own takes its points from there, with the time of their data and of their run. If only some providers can be read, their new data is used, and each of the others keeps its own last good result, with its own data time and its own 14 days. A provider of OCPDB counts as read only if all its pages arrived. If the tariffs or their assignments to the chargers are not complete, no new German data is used, as prices could be wrong.

A result that is more than 30% lower than the last good one is not used. Some providers have only a few chargers, so for a German provider a loss of up to 10 sites and 10 points with a price is accepted, whatever its size. A result without any point is never accepted.

## Finland

`fintraffic` is the [national access point of Fintraffic](https://www.digitraffic.fi/en/road-traffic/afir/), with the chargers and tariffs of all operators, read without a key.

- Only tariffs of the type `AD_HOC_PAYMENT` give a price. Those without a type, about half of all, can be prices for customers. They are used only for operators in `UNMARKED_TARIFFS_IN_USE`. A tariff that a charger names but the source does not publish counts like one without a type.
- Prices without VAT get 25.5%. A tariff that does not say whether VAT is included gives no price.
- A price that depends on the power while charging is unknown.
- The IDs of the points are not published, because no live status is requested with them.

## Ireland and Lithuania

| Source | Country | Content |
|---|---|---|
| `tii` | Ireland | [National access point of Transport Infrastructure Ireland](https://data.gov.ie/dataset/dxp-ocpi-api-service-ev-charging-infrastructure-data): chargers and tariffs of all operators, read without a key |
| `vialietuva` | Lithuania | [National access point of AB Via Lietuva](https://ev.vialietuva.lt/en/data-provision): the same, with the locations in pages |

The tariffs have no mark for paying without a contract. So a point has a price only if all of this is true:

- Its operator is in `OPERATORS` of the source, which names the evidence, its date and the lowest published price per kWh for AC and DC.
- All its tariffs belong to this operator, and its connectors have the same ones.
- No tariff states that VAT is included, as the amounts of the listed operators are read as net. 9% are added in Ireland (23% to IONITY's blocking fee), 21% in Lithuania.
- No price per kWh, with VAT and rounded to cents, is below the lowest one. For Eleport, only the amounts that its page lists count.
- For Ignitis, the tariff has the blocking fee that its page names for all DC chargers.

All other chargers are in the dataset without a price. The IDs of the points are not published, because no live status is requested with them. If a page of the Lithuanian locations cannot be read, the whole source counts as failed.

## Italy and Czechia

| Source | Countries | Content |
|---|---|---|
| `osm` | Italy, San Marino, Vatican City | Chargers of [OpenStreetMap](https://www.openstreetmap.org/copyright), without prices |
| `osm_cz` | Czechia | The same, without prices |

Czechia is shown as locations only: no price is read, also where OpenStreetMap states one, and there is no live status. OpenStreetMap is incomplete; it was not compared with an official list. The power of most Czech chargers (about 70%) is not stated there, and such a charger counts as slow (below 50 kW). Each of the two sources has a history of its own, so the failure of one does not affect the other. How they are read is described under [The published state](#the-published-state).

## Two publications a day

Reading OCPDB can take hours, all other sources take a few minutes. So one run of the daily workflow usually builds and publishes twice:

1. `--keep ocpdb`: everything except OCPDB is read and published, also the German export and register. Each provider of OCPDB keeps the data of its last good result, with its data time. Before the first publication there is none, so until the second publication Germany is shown from the export and the register.
2. `--keep qualicharge,ndw,fintraffic,tii,vialietuva,charging_export_de,charging_export,osm,osm_cz,bnetza,sfoe`: only OCPDB is read. Everything else is taken from the first publication, which this build reads with `--previous-dir`. If the first build could not read Italy or Czechia, `osm` or `osm_cz` is left out of `--keep` and named with `--patient`, so this build reads it again. The workflow learns this from the output `failed_sources` of the first build, which names the sources that failed, also those whose history stands in. No other source is read again.

`--patient` takes a comma-separated list of source names that have a patient way of reading, which are `osm` and `osm_cz`. Such a source, if it is read, waits longer for a busy server, but once the other sources of its dataset are read, only as long as its requests succeed, so it delays the publication of Germany little. `osm_cz` is read after `osm`, so `osm` does not count it among the other sources. A source that starts only when all other sources are read is read as without `--patient`.

`--keep` takes a comma-separated list of source names. A kept source is not downloaded. Its history is used and saved unchanged, its prices expire after 14 days as usual, and the log calls it `kept`. A name that `--sources` leaves out is ignored. `ocpdb` and `charging_export_de` stand for all their providers, here and for `--accept-drop`. A kept source without a history is not in the dataset. It gives no warning, but counts as missing.

A source is read despite `--keep` if the published index lists it and there is no usable history of it, for example after a change of the fields of the model. Then the rules of the published state apply to it as to any other source. In the daily workflow that happens to Germany, also if it is true for only one of its providers: the first build reads all of Germany, so the other countries wait for it, and there is no second build. The workflow learns this from the output `kept_sources` of the first build.

If the first publication left Switzerland out because its new result did not pass the checks, the second one contains the Swiss data of the last good run, if there is one.

If the first build or its publication fails, there is no second one. If the second fails, the first publication stays. The trigger counts the first publication as today's data, so it does not start such a run again.

## Places near Tesla Superchargers

Once a week, on Monday at 01:47 UTC, `amenities.yml` collects places near Tesla Superchargers. As GitHub drops many scheduled runs, the [trigger](trigger/README.md) also checks daily at 01:47 UTC and starts it if the last successful run is more than 6.5 days old. It runs:

```sh
python -B -m ev_price_data.amenities --output PATH [--previous FILE] [--accept-drop]
```

The positions of the Superchargers and the places come from OpenStreetMap only; no data of Tesla is used. The result is stored on the branch `amenities`, which each run replaces. The daily workflow copies it into both publications as `amenities.json`: it takes the file from the branch, else the published one, else it gives a warning and publishes the prices without it. The prices never depend on it. The content of the file is described in [docs/format.md](docs/format.md#places-near-tesla-superchargers-amenitiesjson).

- **Positions**: elements `amenity=charging_station` with "Tesla" in `brand`, `operator`, `network` or `name`, in Europe (34 to 72 degrees north, 25 degrees west to 45 degrees east) and on the Canary Islands and Madeira. Those that say "destination" and not "supercharger" are left out. Positions closer than 100 m to each other become one.
- **Server**: [overpass-api.de](https://overpass-api.de/), which is told the address of this repository in the User-Agent. One request at a time: one for the positions, then one per 25 positions, with pauses of 15 seconds. Each request has up to 5 attempts.
- **Safeguards**: the run fails, nothing is published and the previous file stays if a request fails for good, an answer is incomplete (it carries a `remark`), there are fewer than 1,500 positions on a first run, or there are more than 30% fewer positions or places than in the previous file. It also fails if the previous file cannot be used, or if the server asks for a pause of more than 5 minutes. To accept a drop or an unusable previous file, start the workflow manually with `accept_drop`; without a usable previous file there must still be 1,500 positions.

## Places near other DC chargers

The files below `amenities/` hold the places near the DC chargers of other operators, by map area. They are described in [docs/format.md](docs/format.md#places-near-other-dc-chargers-amenities).

`amenities.yml` collects them after those near the Superchargers and stores them on the same branch. If that fails, the new file for the Superchargers is published with the previous files for the other chargers, and the run is marked as failed, so the trigger starts it again the next day. If the collection for the Superchargers fails, nothing is published. `accept_drop` applies to both.

Such a repeated run collects only what is missing. Files that are usable and were collected since Monday, midnight UTC, are published again without a change, and leaving them out is no failure. The weekly run on Monday collects everything. A manual start does so on any day with `force`, or with `accept_drop`, which includes it. One case remains: if the collection for the other DC chargers fails every day, it is also repeated every day. That costs little if it fails early, but with a lasting fault near its end it means up to 4 hours of requests per day, until someone fixes the fault or disables the workflow.

The daily workflow copies the files from the branch into both publications, but only if the index is valid and every file that it lists is there with its hash. Otherwise it gives a warning and publishes the prices without them.

```sh
python -B -m ev_price_data.dc_amenities collect --dataset-url URL --output DIRECTORY [--previous DIRECTORY] [--accept-drop] [--user-agent TEXT]
python -B -m ev_price_data.dc_amenities check DIRECTORY
```

`collect` creates the directory `--output`, which must not exist yet. It takes 2 to 4 hours, depending on how busy the server is. `--user-agent` replaces the one with the address of this repository, for runs by hand. `check` fails if the index is unusable, or if a file that it lists is missing or changed.

- **Positions**: those of the sites with DC in the published tiles of the main dataset below `--dataset-url`. DC of any power counts, and points whose current is not stated count from 50 kW, because public AC charging ends at about 44 kW. The dataset of Switzerland and Liechtenstein is not under ODbL, so its positions are not used: there, all charging stations in OpenStreetMap count, also those with only AC. Positions closer than 30 m to each other become one.
- **Server**: as for the Superchargers, but with 100 positions per request.
- **Safeguards**: nothing is written if a request fails for good, if an answer is incomplete, or if there are more than 30% fewer positions, places, or stations in Switzerland and Liechtenstein than in the previous files. The stations count on their own as well, because they are only about 9% of all positions. Without previous files there must be 25,000 positions, among them 2,300 such stations, and 85,000 places. `--accept-drop` accepts a drop or unusable previous files, but never a dataset without any DC charger.

## The published state

Each build reads `index.json` and the histories of the build before, before it reads any source. The first build of a run reads them from the published files, the second from the output of the first. Points of a part that is no longer enabled are removed from a history, and the German rules for positions and prices are applied to it again. So a withdrawn price does not return with an old result, and a stricter rule does not count as a drop of the source.

- A file that does not exist (status 404) means that there is none. Any other failure to download it ends the run, and the published version stays.
- If the index lists a source or a German provider whose history is missing or unusable, the run goes on only with a new result of it that is at most 30% below what the index states (for a German provider, or at most 10 points). To publish anyway, accept a drop of the source (`accept_drop` of the workflow, `--accept-drop` of the runner). All points that the index states for it can then be lost.
- The Swiss dataset in `sfoe/` never ends the run for the other one. If it cannot be built or fails its checks, it is left out with a warning, and its history is kept if there is a usable one. A damaged index of it is ignored. Only if the download of its published state fails, other than with status 404, and there is also no new Swiss result does the run end, as going on would lose that state.
- If today's exchange rates cannot be loaded, those published by an earlier run are used, if they are at most 30 days old. They only decide whether a price is plausible.

Every source that is missing, reused or expired is shown as a warning of the workflow run, and so are German prices that differ from the confirmed ones. A kept source gives a warning only if it has expired. German providers are named like `ocpdb/datex2_enbw`, and those with the same problem share one warning. If a source other than the Swiss one, or a German provider, is missing, the rest is published, and the last step, after the last publication, then fails and names it. Italy, San Marino, Vatican City and Czechia are read from the Overpass server of [Private.coffee](https://overpass.private.coffee/), which is told the address of this repository as contact; all other downloads of the daily build send a generic User-Agent. The weekly collection of [places near Tesla Superchargers](#places-near-tesla-superchargers) uses another server. No other server stands in for Private.coffee. The server is often overloaded and then mostly refuses one query for all of Italy, or it runs out of time. So the data is asked in 9 small parts, one after another: San Marino with Vatican City, and Italy in 8 strips from south to north. Each part is checked when it arrives, and a part that has arrived is not asked again. A missing part is asked again after the others. A busy server refuses a query at once (status 429, or status 504 with "too busy"). Then the next request follows after 10 seconds. A pause is never shorter than the server asks for, and if it asks for more than 5 minutes, reading stops. Any other failure that can pass (another server error, a broken connection, an incomplete or unreadable answer) is repeated only once for the same part, as the server may have run the query. Between two parts that arrive there is a pause of 2 seconds. All parts together have 3 minutes; a request that is already running is not cut off. With `--patient` they have 1 hour, and after 60 refusals the pause after a refusal is 60 seconds. Once the other sources are read, reading goes on only as long as the parts arrive: the first refusal or failure ends it. If not all 9 parts arrive, none is used, and the history is used. Czechia is asked in the same way in 3 strips from south to north, with a history of its own and 2 minutes for all of them without `--patient`. The server is never asked for both at the same time: `osm_cz` is read once `osm` has ended, whether it succeeded or not, and at once if `osm` is kept or not selected. If reading `osm` failed in a download, the server is first left alone for 10 seconds, or as long as it asked for in its last answer; if that is more than 5 minutes, it is not asked for `osm_cz`, which counts as failed. The time for `osm_cz` starts after this pause. The download for Germany pauses 5 seconds between pages. After a block (status 429) it waits as long as the server says. If the server does not say, it waits 1, 2, 5, 10 and then 20 minutes for blocks in a row. If the pages of one provider cannot be read for another reason, the download goes on with the next provider. It ends after 4 hours, or if the server asks for a pause of more than an hour. The providers that are complete by then are used, and the history is used for the others. If this happens before all tariffs are read, the history is used for all providers.

## Checking a running build

GitHub does not show the log of a running job through `gh`. Each of the two builds therefore writes its progress to a check run of its own, both named `Dataset progress`. The title names the kept sources: `kept: ocpdb` is the first build, the second keeps all others. If the second one reads Italy or Czechia again, `osm` or `osm_cz` is not among them, and the title shows it as being read with Germany. A first build that reads Germany names none. A build updates its check run at most every 30 seconds, and at least every 2 minutes.

Find the run:

```sh
gh run list --workflow daily.yml --limit 5
```

Read the progress of the current build. Replace `RUN_ID` with the ID from the list:

```sh
sha=$(gh run view RUN_ID --json headSha --jq .headSha)
gh api "repos/{owner}/{repo}/commits/$sha/check-runs?check_name=Dataset%20progress&filter=all&per_page=100" --jq '[.check_runs[] | select(.external_id == "RUN_ID")] | max_by(.id) | if . == null then "No check run yet" else .output.title, .output.summary end'
```

In PowerShell 7, set the variable in this way, and then use the same `gh api` command:

```powershell
$sha = gh run view RUN_ID --json headSha --jq .headSha
```

The text starts with the time of the last update. If that time is more than a few minutes old and the check run is not completed, the run hangs, or the updates fail. The log says so once if they fail.

After the run has ended, read the whole log. The summary tables of both builds are also on the page of the run.

```sh
gh run view RUN_ID --log
```

A block by the German server is not a fault. Its log line looks like this:

```
... [ocpdb] page 7, locations datex2_enbw offset 1000: HTTP 429, Retry-After not sent, ...; waiting 60 s, next attempt at 2026-12-26 04:10:00 UTC
```

The download goes on at the stated time. A line with `giving up` means that the download ends there. If providers are missing at the end, a line says which are complete, which are not and why:

```
... [ocpdb] complete: datex2_ecomovement, datex2_chargecloud; not complete: datex2_enbw (failed after 1 pages: ...), datex2_smatrics (not started), ...
```

In the table, the state of `ocpdb` is then `partial`, and the reason names the providers whose new data is not used. If it is `failed`, no provider could be read.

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
| `APP_ONLY` in `sources/finland.py` | Which Finnish operators' prices are not used although they are marked for ad-hoc payment: Aimo Charge (`NO*AIM`), which says that charging takes its app |
| `PRICE_OF_THE_MOMENT` in `sources/finland.py` | Which Finnish operators' prices are not used because the source states only the one that applies at the moment: Neste (`FI*NES`), which is cheaper at night at many stations |
| `ONE_PRICE_PER_CURRENT` in `sources/finland.py` | At which Finnish operators a point with the tariff of the other current has an unknown price: Lidl (`FI*LDL`), which has one tariff for AC and one for DC |
| `UNMARKED_TARIFFS_IN_USE` in `sources/finland.py` | At which Finnish operators a tariff without a type applies without a contract. Empty so far |
| `OPERATORS` in `sources/tii.py` and `sources/vialietuva.py` | Which Irish and Lithuanian operators' prices are used, and the lowest price that each of them publishes |
| `VAT_READINGS` in `sources/switzerland.py` | Which Swiss operators' amounts are not read as `tax_included` says |
| `_END_DATE_INCLUDED` in `sources/netherlands.py` | Which Dutch operators mean the last day of a price by its end date, not the first day without it: Vattenfall InCharge (`NUO`) |
| `APPROXIMATE_PRICES` in `prices.py` | Whose prices are published as approximate: Vattenfall InCharge (`NL*NUO`, price of its charging card) and E-Flux by Road (`NL*EFL`, probably with a roaming surcharge) |
| `_EBORN_...` in `sources/france.py` | How the prices of eborn (`FREBN`) are corrected: 0.371 EUR/kWh is published as 0.433 up to 25 kW and is unknown above, 0.504 as 0.573 (in a tariff updated from 2027-01-01 on, both are unknown), and every paid price gets the minimum of 0.50 EUR per session that the source lacks. A price from a tariff last updated before 2027-01-01 is unknown from 2027-02-01 (`_EBORN_OLD_PRICES_END`): eborn may change its prices every January, but on 2027-01-01 its page still stated those of 2026 |
| `_PLENITUDE` in `sources/france.py` | That all prices of Plenitude On The Road (`FRPLN`) are unknown, because the source lacks its parking fee and its higher price after 60 minutes |
| `_CONFIRMED_PRICES` in `sources/germany.py` | Which prices of Eco-Movement in Germany are used: only those equal to the price that the operator itself publishes for paying without a contract. Where the source is up to 1 ct lower, the price of the operator is published. All others are unknown, also those of ORLEN, whose minimum per session is missing in the source. The price of IONITY is published although its page mentions a blocking fee from 0.10 EUR/min after 60 minutes that the source lacks and that may not apply in Germany; the app says so. A price that the operator announces for a later day, as Fastned does for 2027-01-05, applies only from that day, and the old one until then. The log counts, per operator, the prices that differ from the table, which then needs a new check |
| `_DOUBTED_PRICES` in `sources/germany.py` | Which operators' prices are unknown in the German sources other than Eco-Movement, among them EWE Go, whose own pages contradict each other |
| `_ANNOUNCED_CHANGES` in `sources/germany.py` | Which old prices in the German sources other than Eco-Movement end on an announced day: those of Stadtwerke Stuttgart (AC 0.49, DC 0.59) on 2027-01-01. Other amounts from the source are used as usual |
| `FEEDS` in `sources/germany_export.py` | Which providers of the German export are used, with offer, licence, approval, and whose prices confirm them. `mob-echs` is only for choosing prices |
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

Code: [MIT](LICENSE). Dataset: [ODbL 1.0](LICENSE-DATA.md), with the credits of its sources, which `index.json` lists. For Germany these include the data providers and MobiData BW for `ocpdb`; the data providers, Mobilithek and jeroentrappers/charging (ODbL 1.0) for `charging_export_de`, which also decides on prices of e-clearing.net in `ocpdb`; and "Bundesnetzagentur.de" (CC BY 4.0) for `bnetza`. The data for Finland, `fintraffic`, is that of Fintraffic / digitraffic.fi (CC BY 4.0). The data for Ireland, `tii`, is that of Transport Infrastructure Ireland (TII), data.gov.ie, and that for Lithuania, `vialietuva`, of AB Via Lietuva, ev.vialietuva.lt (both CC BY 4.0). The data of `osm` and `osm_cz` is that of the OpenStreetMap contributors (ODbL 1.0). `amenities.json` and the files below `amenities/` are two separate databases under ODbL 1.0, © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright). The Swiss data in `sfoe/` is not under ODbL, and CC BY 4.0 records stay under CC BY 4.0; see [LICENSE-DATA.md](LICENSE-DATA.md).

[NOTICE.md](NOTICE.md) lists every source with its credit, licence, links and changes. The notice for Switzerland and Liechtenstein is [docs/NOTICE-sfoe.md](docs/NOTICE-sfoe.md), published as `sfoe/NOTICE.md`. The daily workflow publishes these files and `LICENSE-DATA.md` with the data.

- **Exchange rates**: `history/eurofxref-daily.xml` holds the reference rates of the European Central Bank, unchanged and not under ODbL. They are available free of charge at <https://www.ecb.europa.eu>.
- **Natural Earth**: the outline of Germany in the code is simplified from [Natural Earth](https://www.naturalearthdata.com/) (public domain, as noted in the code).

A new source needs its terms in three places:

1. `SOURCE_DESCRIPTIONS` in `ev_price_data/run.py`: name, credit, licence with its link, note on changes and link to the source.
2. `NOTICE.md`, or `docs/NOTICE-sfoe.md` for the Swiss dataset. A unit test compares both with `SOURCE_DESCRIPTIONS`.
3. The licence information of every app that shows this data.

A published file under other terms also needs its own statement in `LICENSE-DATA.md`.
