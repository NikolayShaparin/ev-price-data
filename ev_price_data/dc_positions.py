"""The rule for which published sites have DC charging."""

from collections.abc import Mapping
from typing import Any

# Public AC charging ends at about 44 kW, so a point of this power has DC even if its current is not stated.
_DC_FROM_KW = 50


def has_dc(site: Mapping[str, Any]) -> bool:
    """Whether a site, as published in a tile file, has at least one power class with DC."""
    return any(is_dc(power_class) for power_class in site["classes"])


def is_dc(power_class: Mapping[str, Any]) -> bool:
    """DC of any power counts. A class whose current is not stated counts from 50 kW."""
    current = power_class.get("current")
    if current is None:
        return power_class.get("kw", 0) >= _DC_FROM_KW
    return current == "DC"
