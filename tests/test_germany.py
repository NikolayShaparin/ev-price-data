import io
import json
import tempfile
import unittest
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

from ev_price_data.download import DownloadError
from ev_price_data.duplicates import without_duplicates
from ev_price_data.model import ChargingPoint, ComponentKind, Current, Tariff, TariffUse, Tax
from ev_price_data.prices import price_of
from ev_price_data.sources import germany
from ev_price_data.sources.germany import ENABLED_SUB_SOURCES, download_files, read_points

NOW = datetime(2026, 12, 25, 12, tzinfo=UTC)
CHANGED = "2026-12-24T10:00:00Z"


def component(price: Any = 0.5, *, kind: str | None = "ENERGY", **fields: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"price": price, **fields}
    if kind is not None:
        result["type"] = kind
    return result


def tariff(
    tariff_id: str,
    source: str,
    *components: dict[str, Any],
    tax_included: str | None = "NO",
    elements: list[dict[str, Any]] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": tariff_id,
        "source": source,
        "currency": "EUR",
        "last_updated": CHANGED,
        "elements": elements if elements is not None else [{"price_components": list(components)}],
    }
    if tax_included is not None:
        data["tax_included"] = tax_included
    return data | fields


def association(
    tariff_id: str,
    source: str,
    *evse_uids: str,
    audience: str = "AD_HOC_PAYMENT",
    **fields: Any,
) -> dict[str, Any]:
    return {
        "id": f"a-{tariff_id}",
        "source": source,
        "tariff_id": tariff_id,
        "audience": audience,
        "start_date_time": "2026-01-01T00:00:00+00:00",
        "last_updated": CHANGED,
        "evses": [{"evse_uid": uid} for uid in evse_uids],
        **fields,
    }


def location(
    loc_id: str,
    source: str,
    evse_uid: str = "1001",
    evse_id: str = "DE*ABC*E1",
    *,
    power_w: int = 150000,
    power_type: str = "DC",
    operator_name: str = "Example CPO",
    emobility_uid: str | None = "DEABC",
    status: str = "AVAILABLE",
    publish: bool = True,
    country: str = "DEU",
    **fields: Any,
) -> dict[str, Any]:
    operator: dict[str, Any] = {"name": operator_name}
    if emobility_uid is not None:
        operator["emobility_uid"] = emobility_uid
    return {
        "id": loc_id,
        "source": source,
        "name": "Test Hub",
        "country": country,
        "publish": publish,
        "coordinates": {"latitude": 48.7758, "longitude": 9.1829},
        "operator": operator,
        "charging_pool": [
            {
                "id": f"p-{loc_id}",
                "evses": [
                    {
                        "uid": evse_uid,
                        "evse_id": evse_id,
                        "status": status,
                        "last_updated": CHANGED,
                        "connectors": [
                            {
                                "standard": "IEC_62196_T2_COMBO",
                                "power_type": power_type,
                                "max_voltage": 920,
                                "max_amperage": 200,
                                "max_electric_power": power_w,
                            }
                        ],
                    }
                ],
            }
        ],
        **fields,
    }


def page(items: list[Any], next_offset: int | None = None) -> str:
    return json.dumps({"items": items, "total_count": len(items), "next_offset": next_offset})


class _FakeResponse(io.BytesIO):
    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        self.headers = {"Content-Length": str(len(body))}

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class GermanyTest(unittest.TestCase):
    def read(
        self,
        *,
        tariffs: list[dict[str, Any]],
        associations: list[dict[str, Any]],
        locations: dict[str, list[dict[str, Any]]],
    ) -> list[ChargingPoint]:
        self.problems: Counter[str] = Counter()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            t_path = root / "tariffs.json"
            t_path.write_text(page(tariffs), encoding="utf-8")
            a_path = root / "tariff-associations.json"
            a_path.write_text(page(associations), encoding="utf-8")
            loc_paths: dict[str, list[Path]] = {}
            for sub_source, items in locations.items():
                l_path = root / f"locations-{sub_source}.json"
                l_path.write_text(page(items), encoding="utf-8")
                loc_paths[sub_source] = [l_path]
            return list(read_points([t_path], [a_path], loc_paths, self.problems))

    def price(self, point: ChargingPoint) -> Tariff | None:
        return price_of(point, NOW, {})

    def test_point_fields_and_party(self) -> None:
        [point] = self.read(
            tariffs=[
                tariff(
                    "1",
                    "datex2_enbw",
                    component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "19"}]),
                )
            ],
            associations=[association("1", "datex2_enbw", "1001")],
            locations={"datex2_enbw": [location("L1", "datex2_enbw", "1001", "DE*ENBW*E1", emobility_uid="DEENW")]},
        )
        self.assertEqual(
            (point.source_key, point.country, point.time_zone, point.point_id, point.party),
            ("ocpdb/datex2_enbw", "DE", "Europe/Berlin", "1001", "DE*ENW"),
        )
        self.assertEqual((point.evse_id, point.power_kw, point.current), ("DE*ENBW*E1", 150.0, Current.DC))
        self.assertEqual(point.updated, datetime(2026, 12, 24, 10, tzinfo=UTC))
        result = self.price(point)
        assert result is not None
        self.assertEqual(result.prices[0].price, Decimal("0.5950"))

    def test_component_tax_and_fractional_vat_rate(self) -> None:
        [point] = self.read(
            tariffs=[
                tariff(
                    "1",
                    "datex2_ecomovement",
                    component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "0.19"}]),
                    tax_included="YES",
                )
            ],
            associations=[association("1", "datex2_ecomovement", "1001")],
            locations={"datex2_ecomovement": [location("L1", "datex2_ecomovement")]},
        )
        # Component tax_included=False overrides tariff-level "YES".
        self.assertEqual(point.tariffs[0].components[0].tax, Tax.NET)
        result = self.price(point)
        assert result is not None
        self.assertEqual(result.prices[0].price, Decimal("0.5950"))

    def test_net_with_zero_vat_stays_unknown(self) -> None:
        [point] = self.read(
            tariffs=[
                tariff(
                    "1",
                    "datex2_ecomovement",
                    component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "0"}]),
                )
            ],
            associations=[association("1", "datex2_ecomovement", "1001")],
            locations={"datex2_ecomovement": [location("L1", "datex2_ecomovement")]},
        )
        self.assertIsNone(self.price(point))

    def test_chargecloud_unlabelled_reads_as_gross(self) -> None:
        [point] = self.read(
            tariffs=[tariff("1", "datex2_chargecloud", component(0.52), tax_included=None)],
            associations=[association("1", "datex2_chargecloud", "1001")],
            locations={"datex2_chargecloud": [location("L1", "datex2_chargecloud")]},
        )
        result = self.price(point)
        assert result is not None
        self.assertEqual(result.prices[0].price, Decimal("0.5200"))

    def test_gross_ignores_zero_vat_and_converts_time_per_hour(self) -> None:
        [point] = self.read(
            tariffs=[
                tariff(
                    "1",
                    "datex2_wirelane",
                    component(0.49, tax_included=True, taxes=[{"name": "VAT", "percentage": "0"}]),
                    tax_included="YES",
                    elements=[
                        {"price_components": [component(0.49, tax_included=True, taxes=[{"name": "VAT", "percentage": "0"}])]},
                        {"price_components": [component(6.0, kind="TIME", tax_included=True)], "restrictions": {"min_duration": 3600}},
                    ],
                )
            ],
            associations=[association("1", "datex2_wirelane", "1001")],
            locations={"datex2_wirelane": [location("L1", "datex2_wirelane")]},
        )
        result = self.price(point)
        assert result is not None
        self.assertEqual(result.prices[0].price, Decimal("0.4900"))
        self.assertEqual(result.fees[0].kind, ComponentKind.CHARGING)
        self.assertEqual(result.fees[0].price, Decimal("0.1000"))
        self.assertEqual(result.fees[0].after, 60)

    def test_missing_component_type_marks_tariff_unsupported_without_crashing(self) -> None:
        [point] = self.read(
            tariffs=[
                tariff(
                    "1",
                    "datex2_ecomovement",
                    component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "19"}]),
                    component(7.2, kind=None, tax_included=False),
                )
            ],
            associations=[association("1", "datex2_ecomovement", "1001")],
            locations={"datex2_ecomovement": [location("L1", "datex2_ecomovement")]},
        )
        self.assertIn("missing component type", point.tariffs[0].unsupported)
        self.assertIsNone(self.price(point))
        self.assertEqual(self.problems["tariff: unreadable"], 0)

    def test_typeless_zero_placeholder_is_ignored_while_nonzero_stays_unsupported(self) -> None:
        [zero_ok, nonzero_bad] = self.read(
            tariffs=[
                tariff(
                    "1",
                    "datex2_e_clearing_net",
                    component(0.454, tax_included=False),
                    component(0.0, kind=None, tax_included=False),
                ),
                tariff(
                    "2",
                    "datex2_e_clearing_net",
                    component(0.5662, tax_included=False),
                    component(7.2, kind=None, tax_included=False),
                ),
            ],
            associations=[
                association("1", "datex2_e_clearing_net", "1001"),
                association("2", "datex2_e_clearing_net", "1002"),
            ],
            locations={
                "datex2_e_clearing_net": [
                    location("L1", "datex2_e_clearing_net", "1001", "DE*SWK*E1"),
                    location("L2", "datex2_e_clearing_net", "1002", "DE*SWK*E2"),
                ]
            },
        )
        self.assertEqual(zero_ok.tariffs[0].unsupported, frozenset())
        price = self.price(zero_ok)
        assert price is not None
        self.assertEqual(price.prices[0].price, Decimal("0.5403"))
        self.assertIn("missing component type", nonzero_bad.tariffs[0].unsupported)
        self.assertIsNone(self.price(nonzero_bad))
        self.assertEqual(self.problems["tariff: unreadable"], 0)

    def test_e_clearing_net_prefixes_pairs_and_ecomovement_preference(self) -> None:
        points = self.read(
            tariffs=[
                tariff("1", "datex2_ecomovement", component(0.50, tax_included=False, taxes=[{"name": "VAT", "percentage": "19"}])),
                tariff("2", "datex2_e_clearing_net", component(0.52, tax_included=False), tax_included="NO"),
                tariff("3", "datex2_e_clearing_net", component(0.378, tax_included=False), tax_included="NO"),
                tariff("4", "datex2_e_clearing_net", component(0.513, tax_included=False), tax_included="NO"),
            ],
            associations=[
                association("1", "datex2_ecomovement", "1001"),
                association("2", "datex2_e_clearing_net", "2002"),
                association("2", "datex2_e_clearing_net", "2003"),
                association("2", "datex2_e_clearing_net", "2004"),
                association("2", "datex2_e_clearing_net", "2005"),
                association("3", "datex2_e_clearing_net", "2006"),
                association("4", "datex2_e_clearing_net", "2006"),
            ],
            locations={
                "datex2_ecomovement": [location("L1", "datex2_ecomovement", "1001", "DE*GFX*E1")],
                "datex2_e_clearing_net": [
                    location("L2", "datex2_e_clearing_net", "2002", "DE*GFX*E1"),
                    location("L3", "datex2_e_clearing_net", "2003", "DE*GFX*E2"),
                    location("L4", "datex2_e_clearing_net", "2004", "DE*MBL*E1"),
                    location("L5", "datex2_e_clearing_net", "2005", "DE*WSW*E1"),
                    location("L6", "datex2_e_clearing_net", "2006", "DE*SLG*E1"),
                ],
            },
        )
        deduped = list(without_duplicates(points, self.problems))
        self.assertEqual(
            [(p.source_key, p.evse_id) for p in deduped],
            [
                ("ocpdb/datex2_ecomovement", "DE*GFX*E1"),
                ("ocpdb/datex2_e_clearing_net", "DE*GFX*E2"),
                ("ocpdb/datex2_e_clearing_net", "DE*MBL*E1"),
                ("ocpdb/datex2_e_clearing_net", "DE*WSW*E1"),
                ("ocpdb/datex2_e_clearing_net", "DE*SLG*E1"),
            ],
        )
        self.assertEqual(self.problems["point: also in a preferred source"], 1)
        self.assertEqual(self.problems["point: e-clearing.net surcharged prefix"], 3)
        eco_price = self.price(deduped[0])
        assert eco_price is not None
        self.assertEqual(eco_price.prices[0].price, Decimal("0.5950"))
        self.assertIsNone(self.price(deduped[1]))
        self.assertIsNone(self.price(deduped[2]))
        wsw_price = self.price(deduped[3])
        assert wsw_price is not None
        self.assertEqual(wsw_price.prices[0].price, Decimal("0.6188"))
        # Conflicting unrestricted tariff pair stays unknown instead of guessing AC/DC order.
        self.assertIsNone(self.price(deduped[4]))

    def test_e_clearing_net_hides_surcharged_unchecked_and_unidentified_points(self) -> None:
        evse_ids = [
            "DE*VIA*E1",
            "DE*QPA*E1",
            "DE*MBY*E1",
            "DE MBL E1",
            "de.gfx.e1",
            "",
            None,
            "*-*",
            "DE*WSW*E1",
        ]
        uids = [str(2000 + i) for i in range(len(evse_ids))]
        points = self.read(
            tariffs=[tariff("1", "datex2_e_clearing_net", component(0.52, tax_included=False))],
            associations=[association("1", "datex2_e_clearing_net", *uids)],
            locations={
                "datex2_e_clearing_net": [
                    location(f"L{uid}", "datex2_e_clearing_net", uid, evse_id)  # type: ignore[arg-type]
                    for uid, evse_id in zip(uids, evse_ids)
                ]
            },
        )
        self.assertEqual([p.point_id for p in points], uids)
        self.assertEqual([p.point_id for p in points if self.price(p) is not None], [uids[-1]])
        self.assertEqual(self.problems["point: e-clearing.net surcharged prefix"], 3)
        self.assertEqual(self.problems["point: e-clearing.net unchecked prefix"], 2)
        self.assertEqual(self.problems["point: e-clearing.net without EVSE ID"], 3)

    def test_prefix_rules_apply_to_e_clearing_net_only(self) -> None:
        [point] = self.read(
            tariffs=[
                tariff("1", "datex2_enbw", component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "19"}]))
            ],
            associations=[association("1", "datex2_enbw", "1001")],
            locations={"datex2_enbw": [location("L1", "datex2_enbw", "1001", "DE*QPA*E1")]},
        )
        self.assertIsNotNone(self.price(point))

    def test_doubted_prices_are_unknown_and_stay_so_in_other_sub_sources(self) -> None:
        listed = {
            "1": ("DE*BPE*E1", "Some name"),
            "2": ("DE*XXX*E2", "Aral pulse"),
            "3": ("DE*TMO*E3", "Stadtwerke Example"),
            "4": ("DE*XXX*E4", "TEAG Mobil"),
            "5": ("NLLMSE1000011943*1", "ENTEGA"),
            "6": ("de-jeg-e6", "Some name"),
            "7": ("DE*XXX*E7", "JOLT Energy"),
            "8": ("DE*ELI*E8", "Some name"),
            "9": ("NLLMSE1000000009*1", "Ecotap"),
        }
        sources = ("datex2_ecomovement", "datex2_e_clearing_net")
        points = self.read(
            tariffs=[
                tariff("1", source, component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "19"}]))
                for source in sources
            ],
            associations=[association("1", source, *listed) for source in sources],
            locations={
                source: [
                    location(f"L{uid}", source, uid, evse_id, operator_name=name)
                    for uid, (evse_id, name) in listed.items()
                ]
                for source in sources
            },
        )
        deduped = list(without_duplicates(points, self.problems))
        self.assertEqual([p.point_id for p in deduped], list(listed))
        self.assertEqual({p.source_key for p in deduped}, {"ocpdb/datex2_ecomovement"})
        self.assertEqual([p.point_id for p in deduped if self.price(p) is not None], ["9"])
        self.assertEqual([p.point_id for p in points if self.price(p) is not None], ["9", "9"])
        for operator, count in {"Aral pulse": 4, "TEAG": 4, "ENTEGA": 2, "JOLT": 4, "Eliso": 2}.items():
            self.assertEqual(self.problems[f"point: price of {operator} doubted"], count, operator)

    def kept(self, positions: dict[str, tuple[float, float]]) -> list[str]:
        """The names of the positions whose points are read."""
        points = self.read(
            tariffs=[],
            associations=[],
            locations={
                "datex2_enbw": [
                    location(name, "datex2_enbw", name, f"DE*{n}", coordinates={"latitude": lat, "longitude": lon})
                    for n, (name, (lat, lon)) in enumerate(positions.items())
                ]
            },
        )
        return [p.point_id for p in points if p.point_id is not None]

    def test_keeps_points_at_the_border_and_on_islands(self) -> None:
        positions = {
            "List on Sylt": (55.017, 8.437),
            "Heligoland": (54.182, 7.886),
            "Borkum": (53.588, 6.662),
            "Putgarten on Ruegen": (54.670, 13.412),
            "Flensburg harbour": (54.806, 9.433),
            "Selfkant": (51.020, 5.920),
            "Aachen Koepfchen": (50.720, 6.115),
            "Perl": (49.473, 6.378),
            "Kehl": (48.574, 7.803),
            "Weil am Rhein": (47.589, 7.611),
            "Buesingen": (47.697, 8.690),
            "Konstanz": (47.660, 9.175),
            "Oberstdorf": (47.409, 10.279),
            "Berchtesgaden": (47.630, 13.001),
            "Passau": (48.574, 13.465),
            "Goerlitz": (51.153, 14.989),
        }
        self.assertEqual(self.kept(positions), list(positions))

    def test_skips_positions_outside_germany_whatever_the_country_says(self) -> None:
        positions = {
            "Portugal": (38.59, -7.91),
            "Romania": (46.7, 27.2),
            "latitude and longitude swapped": (11.0, 49.0),
            "Amsterdam": (52.373, 4.893),
            "Prague": (50.087, 14.421),
            "Vienna": (48.208, 16.373),
            "Zurich": (47.377, 8.540),
            "Strasbourg centre": (48.583, 7.710),
            "Copenhagen": (55.676, 12.568),
            "Poznan": (52.406, 16.925),
        }
        self.assertEqual(self.kept(positions), [])
        self.assertEqual(self.problems["point: position not in Germany"], len(positions))

    def test_malformed_records_affect_only_themselves(self) -> None:
        bad_status = location("L1", "datex2_enbw", "1", "DE*1", status=["x"])  # type: ignore[arg-type]
        bad_connectors = location("L2", "datex2_enbw", "2", "DE*2")
        bad_connectors["charging_pool"][0]["evses"][0]["connectors"] = 5
        points = self.read(
            tariffs=[],
            associations=[],
            locations={"datex2_enbw": [bad_status, bad_connectors, location("L3", "datex2_enbw", "3", "DE*3")]},
        )
        self.assertEqual([p.point_id for p in points], ["3"])
        self.assertEqual(self.problems["point: unreadable"], 2)

    def test_enabled_sub_sources_order_and_exclusions(self) -> None:
        self.assertLess(
            ENABLED_SUB_SOURCES.index("datex2_ecomovement"),
            ENABLED_SUB_SOURCES.index("datex2_e_clearing_net"),
        )
        for excluded in (
            "datex2_tesla",
            "datex2_eulektro",
            "datex2_midorion",
            "eaaze_pbw",
            "heilbronn_neckarbogen",
            "ochp_albwerk",
            "opendata_swiss",
            "bnetza_api",
        ):
            self.assertNotIn(excluded, ENABLED_SUB_SOURCES)

    def test_skips_removed_unpublished_and_foreign_points(self) -> None:
        points = self.read(
            tariffs=[],
            associations=[],
            locations={
                "datex2_enbw": [
                    location("L1", "datex2_enbw", "1", "DE*1", status="REMOVED"),
                    location("L2", "datex2_enbw", "2", "DE*2", publish=False),
                    location("L3", "datex2_enbw", "3", "AT*3", country="AUT"),
                ]
            },
        )
        self.assertEqual(points, [])
        self.assertEqual(self.problems["point: removed or planned"], 1)
        self.assertEqual(self.problems["point: not for publication"], 1)
        self.assertEqual(self.problems["point: position not in Germany"], 1)

    def test_association_audience_and_missing_tariff(self) -> None:
        [regular, missing] = self.read(
            tariffs=[
                tariff("1", "datex2_enbw", component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "19"}]))
            ],
            associations=[
                association("1", "datex2_enbw", "1001", audience="REGULAR"),
                association("999", "datex2_enbw", "1002", audience="AD_HOC_PAYMENT"),
            ],
            locations={
                "datex2_enbw": [
                    location("L1", "datex2_enbw", "1001", "DE*1"),
                    location("L2", "datex2_enbw", "1002", "DE*2"),
                ]
            },
        )
        self.assertEqual(regular.tariffs[0].use, TariffUse.REGULAR)
        self.assertIsNone(self.price(regular))
        self.assertIsNone(self.price(missing))
        self.assertEqual(self.problems["tariff: ID not in the list"], 1)

    def test_download_is_sequential_and_waits_after_429(self) -> None:
        calls: list[str] = []
        sleeps: list[float] = []
        first_429 = True

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            nonlocal first_429
            url = request.full_url
            calls.append(url)
            if "tariffs?limit=1000&offset=0" in url and first_429:
                first_429 = False
                raise HTTPError(url, 429, "Too Many Requests", {"Retry-After": "120"}, None)  # type: ignore[arg-type]
            if "tariffs?limit=1000&offset=0" in url:
                return _FakeResponse(page([{"id": "1"}], next_offset=1000).encode())
            return _FakeResponse(page([]).encode())

        with tempfile.TemporaryDirectory() as directory, patch.object(germany, "urlopen", side_effect=fake_urlopen):
            tariffs, associations, locations = download_files(
                Path(directory),
                sub_sources=("datex2_enbw",),
                pause_seconds=60,
                sleep=sleeps.append,
            )

        self.assertEqual(len(tariffs), 2)
        self.assertEqual(len(associations), 1)
        self.assertEqual(len(locations["datex2_enbw"]), 1)
        self.assertEqual(sleeps[0], 600.0)
        self.assertEqual(sleeps[1:], [60, 60, 60, 60])
        self.assertIn("source_uid=datex2_enbw", calls[-1])

    def rate_limited(self, retry_after: str | None, clock: Any) -> tuple[list[str], list[float]]:
        """The requests and pauses until a download that only gets 429 gives up."""
        calls: list[str] = []
        sleeps: list[float] = []

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            calls.append(request.full_url)
            headers = {} if retry_after is None else {"Retry-After": retry_after}
            raise HTTPError(request.full_url, 429, "Too Many Requests", headers, None)  # type: ignore[arg-type]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(germany, "urlopen", side_effect=fake_urlopen),
            self.assertRaises(DownloadError),
        ):
            download_files(Path(directory), sleep=sleeps.append, clock=lambda: clock(sleeps))
        return calls, sleeps

    def test_download_does_not_wait_longer_than_an_hour(self) -> None:
        calls, sleeps = self.rate_limited("86400", lambda _: 0.0)
        self.assertEqual((1, []), (len(calls), sleeps))

    def test_download_gives_up_at_its_deadline(self) -> None:
        # Each request takes so long that only one pause still fits before the end.
        calls, sleeps = self.rate_limited(None, lambda sleeps: len(sleeps) * (germany.MAX_DOWNLOAD_SECONDS - 599.0))
        self.assertEqual((2, [600.0]), (len(calls), sleeps))


if __name__ == "__main__":
    unittest.main()
