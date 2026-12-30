# Licence of the dataset

The published dataset is `index.json` and the files below `all/`, `fast/` and `history/`. Except `history/eurofxref-daily.xml` (see below), it is made available under the [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/). It is separate from the code, which is under the MIT licence in [LICENSE](https://github.com/NikolayShaparin/ev-price-data/blob/main/LICENSE).

The dataset combines data of several sources. Whoever uses it must also give the credits of these sources, which `index.json` lists with their licences. [NOTICE.md](NOTICE.md) lists all sources, with their links and the changes made.

Records of sources that `index.json` lists as CC BY 4.0 remain under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Whoever passes them on keeps their credit, licence link and change note, and applies no technical measures that restrict what that licence allows.

Whether data under CC BY 4.0 can be part of a database under the ODbL is not settled. This dataset therefore keeps the two apart: the ODbL applies to the database as a whole, and each record names its source, so that the records under CC BY 4.0 can be recognised. They remain under that licence. The same source key leads to the credit, the licence and the note on changes in `index.json`. Data of MobiData BW is in addition obtained under the [Data licence Germany – attribution – version 2.0](https://www.govdata.de/dl-de/by-2-0).

Some data for Belgium and Germany is obtained from the [jeroentrappers/charging export](https://charging.appmire.be), which is under the ODbL 1.0, © the respective charge point operators. For e-clearing.net it only decides which of several listed prices applies to a charging point.

If you hold rights in one of the sources and see a problem, please [open an issue](https://github.com/NikolayShaparin/ev-price-data/issues) in the repository of this dataset.

`LICENSE-DATA.md`, `NOTICE.md` and `sfoe/NOTICE.md` describe these licences and are not part of a dataset.

## Exchange rates (`history/eurofxref-daily.xml`)

`history/eurofxref-daily.xml` is not under ODbL. Source: European Central Bank, unchanged, under its [terms](https://www.ecb.europa.eu/services/using-our-site/disclaimer/html/index.en.html). The rates are available free of charge at <https://www.ecb.europa.eu>.

## Places near Tesla Superchargers (`amenities.json`)

`amenities.json` is a separate database, not part of the dataset above. It is made available under the [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/). It contains data of OpenStreetMap: © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright). Whoever uses it must give this credit.

## Places near other DC chargers (`amenities/`)

The files below `amenities/` are another separate database, also under the [Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/). Their places are data of OpenStreetMap: © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright). Whoever uses them must give this credit.

Their positions are those of chargers in the dataset above, whose sources `index.json` and [NOTICE.md](NOTICE.md) list, and in Switzerland and Liechtenstein those of charging stations in OpenStreetMap. They contain no data of the Swiss Federal Office of Energy.

## Switzerland and Liechtenstein (`sfoe/`)

The files below `sfoe/`, except `sfoe/NOTICE.md`, are a separate dataset and are **not** under ODbL. They contain data of the [Swiss Federal Office of Energy (SFOE), Ladestationen für Elektroautos (ich-tanke-strom.ch)](https://opendata.swiss/de/dataset/ladestationen-fuer-elektroautos), under its [terms of use](https://github.com/SFOE/ichtankestrom_Documentation/blob/main/How%20to%20access%20the%20data.md): open use, the source must be given, and commercial use requires the permission of the owner of the data.
