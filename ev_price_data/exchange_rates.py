"""Reference exchange rates (units per euro) from the European Central Bank."""

import xml.etree.ElementTree as ET
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .download import download

ECB_DAILY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"


def download_rates(directory: Path) -> Path:
    """Downloads the daily ECB reference rate XML file."""
    target = directory / "eurofxref-daily.xml"
    download(ECB_DAILY_URL, target)
    return target


def read_rates(path: Path) -> dict[str, Decimal]:
    """Parses ECB XML into `{currency: units_per_euro}`."""
    tree = ET.parse(path)
    rates: dict[str, Decimal] = {}
    for element in tree.iter():
        currency = element.attrib.get("currency")
        raw_rate = element.attrib.get("rate")
        if currency is None or raw_rate is None:
            continue
        try:
            rate = Decimal(raw_rate)
        except InvalidOperation:
            continue
        if rate.is_finite() and rate > 0:
            rates[currency] = rate
    if "CHF" not in rates:
        raise ValueError(f"ECB rate file {path.name} does not contain CHF")
    return rates
