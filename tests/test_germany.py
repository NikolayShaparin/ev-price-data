import gzip
import io
import json
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError

from ev_price_data import history
from ev_price_data.download import DownloadError
from ev_price_data.duplicates import without_duplicates
from ev_price_data.model import ChargingPoint, ComponentKind, Current, Tariff, TariffUse, Tax
from ev_price_data.prices import price_of
from ev_price_data.sites import build_sites
from ev_price_data.sources import germany
from ev_price_data.sources.germany import ENABLED_SUB_SOURCES, download_files, read_points, with_current_rules

from .examples import point, tariff as raw_tariff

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
    original_uid: str | None = None,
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
                        **({} if original_uid is None else {"original_uid": original_uid}),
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

    def test_point_id_is_that_of_the_data_provider_if_there_is_one(self) -> None:
        own = "6dc0d39b-0000-4000-8000-000000000001"
        for original_uid, expected in ((own, own), (None, "1001"), ("", "1001"), (" ", "1001")):
            with self.subTest(original_uid=original_uid):
                [point] = self.read(
                    tariffs=[tariff("1", "datex2_enbw", component(0.5, tax_included=True))],
                    associations=[association("1", "datex2_enbw", "1001")],
                    locations={"datex2_enbw": [location("L1", "datex2_enbw", original_uid=original_uid)]},
                )
                self.assertEqual(point.point_id, expected)
                # The associations name the ID of OCPDB.
                self.assertIsNotNone(self.price(point))

    def test_equal_ids_of_data_providers_keep_points_and_prices_apart(self) -> None:
        def at(uid: str, source: str) -> dict[str, Any]:
            return location(f"L{uid}", source, uid, f"DE*ABC*E{uid}", original_uid="own")

        points = self.read(
            tariffs=[
                tariff("low", "datex2_enbw", component(0.5, tax_included=True)),
                tariff("high", "datex2_enbw", component(0.6, tax_included=True)),
                tariff("low", "datex2_smatrics", component(0.7, tax_included=True)),
            ],
            associations=[
                association("low", "datex2_enbw", "1", "3"),
                association("high", "datex2_enbw", "2"),
                association("low", "datex2_smatrics", "4"),
            ],
            locations={
                "datex2_enbw": [at(uid, "datex2_enbw") for uid in ("1", "2", "3")],
                "datex2_smatrics": [at("4", "datex2_smatrics")],
            },
        )
        self.assertEqual([p.point_id for p in points], ["own"] * 4)
        deduped = list(without_duplicates(points, self.problems))
        self.assertEqual(deduped, points)
        [site] = build_sites(deduped, NOW, {})
        self.assertEqual(
            {(c.source_key, c.tariff and c.tariff.prices[0].price, c.points, c.point_ids) for c in site.classes},
            {
                ("ocpdb/datex2_enbw", Decimal("0.5"), 2, ("own",)),
                ("ocpdb/datex2_enbw", Decimal("0.6"), 1, ("own",)),
                ("ocpdb/datex2_smatrics", Decimal("0.7"), 1, ("own",)),
            },
        )

    def test_id_of_the_data_provider_changes_no_other_result(self) -> None:
        sources = ("datex2_ecomovement", "datex2_e_clearing_net")
        lookup = [
            point(
                raw_tariff("0.69", tax=Tax.UNSTATED),
                source="charging_export_de",
                sub_source="mob-echs",
                evse_id="DE*ABC*E2",
            )
        ]

        def combined(with_original_uid: bool) -> list[ChargingPoint]:
            def at(uid: str, source: str, evse_id: str) -> dict[str, Any]:
                original_uid = f"own-{evse_id}" if with_original_uid else None
                return location(
                    f"L{uid}", source, uid, evse_id, original_uid=original_uid, operator_name="Allego"
                )

            points = self.read(
                tariffs=[
                    tariff("low", source, component(price, tax_included=True))
                    for source, price in zip(sources, (0.76, 0.49))
                ]
                + [tariff("high", sources[1], component(0.69, tax_included=True))],
                associations=[
                    association("low", sources[0], "1"),
                    association("low", sources[1], "2", "3"),
                    association("high", sources[1], "3"),
                ],
                locations={
                    sources[0]: [at("1", sources[0], "DE*ABC*E1")],
                    sources[1]: [at("2", sources[1], "DE*ABC*E1"), at("3", sources[1], "DE*ABC*E2")],
                },
            )
            assigned = germany.with_assigned_tariffs(points, lookup, NOW, self.problems)
            return list(without_duplicates(assigned, self.problems))

        with_ids = combined(True)
        problems = self.problems
        without_ids = combined(False)
        self.assertEqual([p.point_id for p in with_ids], ["own-DE*ABC*E1", "own-DE*ABC*E2"])
        self.assertEqual([p.point_id for p in without_ids], ["1", "3"])
        self.assertEqual([replace(p, point_id=None) for p in with_ids], [replace(p, point_id=None) for p in without_ids])
        self.assertEqual(problems, self.problems)
        found = [self.price(p) for p in with_ids]
        self.assertEqual([t and t.prices[0].price for t in found], [Decimal("0.76"), Decimal("0.69")])

    def test_points_of_an_earlier_run_keep_their_id(self) -> None:
        points = self.read(
            tariffs=[], associations=[], locations={"datex2_enbw": [location("L1", "datex2_enbw")]}
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "datex2_enbw.json.gz"
            history.save(path, history.History(history.Result(tuple(points), NOW, NOW, history.Counts(1, 0))))
            stored = history.load(path)
        assert stored is not None
        self.assertEqual([p.point_id for p in with_current_rules(stored.good.points, Counter())], ["1001"])

    def test_component_tax_and_fractional_vat_rate(self) -> None:
        [point] = self.read(
            tariffs=[
                tariff(
                    "1",
                    "datex2_enbw",
                    component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "0.19"}]),
                    tax_included="YES",
                )
            ],
            associations=[association("1", "datex2_enbw", "1001")],
            locations={"datex2_enbw": [location("L1", "datex2_enbw")]},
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
                    "datex2_enbw",
                    component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "0"}]),
                )
            ],
            associations=[association("1", "datex2_enbw", "1001")],
            locations={"datex2_enbw": [location("L1", "datex2_enbw")]},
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
                    "datex2_enbw",
                    component(0.5, tax_included=False, taxes=[{"name": "VAT", "percentage": "19"}]),
                    component(7.2, kind=None, tax_included=False),
                )
            ],
            associations=[association("1", "datex2_enbw", "1001")],
            locations={"datex2_enbw": [location("L1", "datex2_enbw")]},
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
                tariff("1", "datex2_ecomovement", component(0.5798, tax_included=False, taxes=[{"name": "VAT", "percentage": "19"}])),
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
                "datex2_ecomovement": [location("L1", "datex2_ecomovement", "1001", "DE*GFX*E1", operator_name="Fastned")],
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
        self.assertEqual(eco_price.prices[0].price, Decimal("0.6900"))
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
            "10": ("DE*ODR*E10", "Some name"),
            "11": ("DE*XXX*E11", "EnBW Ostwürttemberg DonauRies AG"),
            "12": ("DE*WAG*E12", "Some name"),
            "13": ("DE*CIW*E13", "Some name"),
            "14": ("DE*XXX*E14", "Citywatt GmbH"),
            "15": ("DE*EBW*E15", "EnBW mobility+ AG und Co.KG"),
            "16": ("DE*XXX*E16", "Westfalen Weser Netz"),
        }
        sources = ("datex2_enbw", "datex2_e_clearing_net")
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
        self.assertEqual({p.source_key for p in deduped}, {"ocpdb/datex2_enbw"})
        self.assertEqual([p.point_id for p in deduped if self.price(p) is not None], ["9", "15", "16"])
        self.assertEqual([p.point_id for p in points if self.price(p) is not None], ["9", "15", "16"] * 2)
        for operator, count in {"Aral pulse": 4, "TEAG": 4, "ENTEGA": 2, "JOLT": 4, "Eliso": 2, "EnBW ODR": 4}.items():
            self.assertEqual(self.problems[f"point: price of {operator} doubted"], count, operator)

    def test_doubted_prices_of_one_current_leave_the_other(self) -> None:
        for operator, evse_id, power_type, price in (
            ("Westfalen", "DE*WAG*E1", "AC_3_PHASE", Decimal("0.5950")),
            ("Westfalen", "DE*WAG*E1", "DC", None),
            ("Westfalen", "DE*WAG*E1", "unknown", None),
            ("Citywatt GmbH", "DE*CIW*E1", "AC_3_PHASE", Decimal("0.5950")),
            ("Citywatt GmbH", "DE*CWC*E1", "DC", None),
            ("EnBW Ostwürttemberg DonauRies AG", "DE*ODR*E1", "AC_3_PHASE", None),
        ):
            with self.subTest(operator=operator, power_type=power_type):
                self.assertEqual(
                    self.priced(0.5, operator, evse_id=evse_id, power_type=power_type, source="datex2_enbw"), price
                )

    def priced(
        self,
        net: float,
        operator: str,
        *,
        kw: float = 150,
        power_type: str = "DC",
        evse_id: str = "DE*ABC*E1",
        source: str = "datex2_ecomovement",
        now: datetime = NOW,
        more: tuple[dict[str, Any], ...] = (),
    ) -> Decimal | None:
        """The published price of a point with this net price."""
        vat = {"tax_included": False, "taxes": [{"name": "VAT", "percentage": "19"}]}
        [point] = self.read(
            tariffs=[
                tariff(
                    "1",
                    source,
                    elements=[{"price_components": [component(net, **vat)]}]
                    + [{**e, "price_components": [c | vat for c in e["price_components"]]} for e in more],
                )
            ],
            associations=[association("1", source, "1001")],
            locations={
                source: [
                    location(
                        "L1",
                        source,
                        "1001",
                        evse_id,
                        power_w=int(kw * 1000),
                        power_type=power_type,
                        operator_name=operator,
                    )
                ]
            },
        )
        result = price_of(point, now, {})
        return None if result is None else result.prices[0].price

    def test_ecomovement_publishes_confirmed_prices(self) -> None:
        ac = "AC_3_PHASE"
        for net, operator, kw, power_type, evse_id, gross in (
            (0.504, "Allego", 7.4, ac, "DE*ALL*E1", "0.6000"),
            (0.55, "Allego", 50, "DC", "DE*ALL*E1", "0.6600"),
            (0.64, "ALLEGO", 300, "DC", "DE*ALL*E1", "0.7616"),
            (0.4, "E-Werk Mittelbaden", 22, ac, "DE*EWM*E1", "0.4760"),
            (0.55, "E-Werk Mittelbaden", 150, "DC", "DE*EWM*E1", "0.6545"),
            (0.5798, "Fastned", 300, "DC", "DE*FAS*E1", "0.6900"),
            (0.6018, "IONITY", 350, "DC", "DE*IOY*E1", "0.7200"),
            (0.6379, "IONITY", 350, "DC", "DE*IOY*E1", "0.7600"),
            (0.3866, "Kaufland", 22, ac, "DE*KDL*E1", "0.4601"),
            (0.4454, "Kaufland", 120, "DC", "DE*KDL*E1", "0.5300"),
            (0.4706, "Kaufland", 150, "DC", "DE*KDL*E1", "0.5600"),
            (0.4874, "Mer Germany", 22, ac, "DE*MER*E1", "0.5800"),
            (0.5798, "Mer Germany", 75, "DC", "DE*MER*E1", "0.6900"),
            (0.6639, "Mer Germany", 400, "DC", "DE*MER*E1", "0.7900"),
            (0.4958, "TotalEnergies", 50, "DC", "DE*TCB*E1", "0.5900"),
            (0.6639, "TotalEnergies", 300, "DC", "DE*TCB*E1", "0.7900"),
            (0.3949, "Vattenfall InCharge", 22, ac, "DE*VAT*E1", "0.4700"),
        ):
            with self.subTest(operator=operator, kw=kw, power_type=power_type, net=net):
                price = self.priced(net, operator, kw=kw, power_type=power_type, evse_id=evse_id)
                self.assertEqual(price, Decimal(gross))

    def test_ecomovement_price_that_differs_from_the_confirmed_one_is_unknown_and_counted(self) -> None:
        problem = "point: price of Allego differs from the one confirmed on 2027-01-01"
        # 0.7699 and 0.75 are still within one cent of 0.76, but nothing below 0.76 is published.
        for net, gross in ((0.647, "0.7699"), (0.63026, "0.7600"), (0.6480, None), (0.6294, None), (0.42, None)):
            with self.subTest(net=net):
                self.assertEqual(self.priced(net, "Allego"), None if gross is None else Decimal(gross))
                self.assertEqual(self.problems[problem], 1 if gross is None else 0)

    def test_ecomovement_checks_every_price_of_a_point(self) -> None:
        night = {"price_components": [component(0.3)], "restrictions": {"start_time": "22:00", "end_time": "06:00"}}
        self.assertIsNone(self.priced(0.64, "Allego", more=(night,)))
        fee = {"price_components": [component(6.0, kind="TIME")], "restrictions": {"min_duration": 3600}}
        self.assertEqual(self.priced(0.64, "Allego", more=(fee,)), Decimal("0.7616"))

    def fees_of(
        self, *steps: tuple[float, int], source: str = "datex2_chargecloud", **restrictions: Any
    ) -> list[tuple[Decimal, int]] | None:
        """Price per minute and first minute of the fees published for these (EUR per hour, from minute) steps.

        `restrictions` apply to the steps from a later minute than 0. None if the price is unknown.
        """
        elements = [{"price_components": [component(0.5, tax_included=True)]}]
        for hourly, minute in steps:
            limits = {"min_duration": minute * 60} | restrictions if minute else {}
            elements.append(
                {"price_components": [component(hourly, kind="TIME", tax_included=True)], "restrictions": limits}
            )
        [point] = self.read(
            tariffs=[tariff("1", source, elements=elements)],
            associations=[association("1", source, "1001")],
            locations={source: [location("L1", source)]},
        )
        result = self.price(point)
        if result is None:
            return None
        self.assertEqual(result.prices[0].price, Decimal("0.5"))
        return [(fee.price, fee.after) for fee in result.fees]

    def test_fee_followed_by_a_later_zero_continues(self) -> None:
        for name, steps in {
            "once": ((6.0, 60), (0, 240)),
            "listed twice": ((6.0, 60), (6.0, 60), (0, 240), (0, 240)),
            "zero from the start listed last": ((6.0, 60), (0, 240), (0, 0)),
            "zero from the start listed first": ((0, 0), (6.0, 60), (0, 240)),
            "zero from an earlier minute as well": ((6.0, 60), (0, 1), (0, 240)),
        }.items():
            with self.subTest(name):
                self.assertEqual(self.fees_of(*steps), [(Decimal("0.1"), 60)])

    def test_fee_of_the_start_followed_by_a_later_zero_continues(self) -> None:
        self.assertEqual(self.fees_of((6.0, 0), (0, 240)), [(Decimal("0.1"), 0)])

    def test_fee_and_zero_from_the_same_minute_stay_unknown(self) -> None:
        for name, steps in {
            "from the start": ((0, 0), (6.0, 0)),
            "from a later minute": ((6.0, 60), (0, 60)),
            "and a later zero": ((6.0, 60), (0, 240), (0, 60)),
            "zero from the start before a fee from the start": ((0, 0), (6.0, 60), (0, 240), (6.0, 0)),
        }.items():
            with self.subTest(name):
                self.assertIsNone(self.fees_of(*steps))

    def test_fees_of_different_amounts_followed_by_a_zero_stay_unknown(self) -> None:
        for name, steps in {
            "rising": ((6.0, 60), (12.0, 120), (0, 240)),
            "falling": ((12.0, 60), (0, 90), (6.0, 120)),
        }.items():
            with self.subTest(name):
                self.assertIsNone(self.fees_of(*steps))

    def test_later_zero_with_a_further_restriction_stays_unknown(self) -> None:
        self.assertIsNone(self.fees_of((6.0, 60), (0, 240), max_kwh=1))

    def test_zero_listed_before_the_fee_still_ends_it(self) -> None:
        self.assertEqual(self.fees_of((0, 240), (6.0, 60)), [(Decimal("0.1"), 60), (Decimal(0), 240)])

    def test_fee_with_a_later_zero_continues_at_points_of_a_confirmed_price(self) -> None:
        offer = tariff(
            "1",
            "datex2_ecomovement",
            elements=[
                {"price_components": [component(6.0, kind="TIME")], "restrictions": {"min_duration": 2700}},
                {"price_components": [component(0, kind="TIME")], "restrictions": {"min_duration": 20700}},
                {"price_components": [component(0.76)]},
                {"price_components": [component(0, kind="TIME")]},
            ],
            tax_included="YES",
        )
        result = self.price(self.one_point("Allego", offer))
        assert result is not None
        self.assertEqual(result.prices[0].price, Decimal("0.7600"))
        self.assertEqual([(fee.price, fee.after) for fee in result.fees], [(Decimal("0.1"), 45)])

    def one_point(self, operator: str, *tariffs: dict[str, Any], audience: str = "AD_HOC_PAYMENT") -> ChargingPoint:
        """A fast charger of this operator in datex2_ecomovement with these tariffs."""
        source = "datex2_ecomovement"
        [result] = self.read(
            tariffs=list(tariffs),
            associations=[association(t["id"], source, "1001", audience=audience) for t in tariffs],
            locations={source: [location("L1", source, operator_name=operator, power_w=120_000)]},
        )
        return result

    def test_ecomovement_checks_tariffs_of_unstated_use(self) -> None:
        for gross, price in ((0.76, Decimal("0.7600")), (0.90, None)):
            offer = tariff("1", "datex2_ecomovement", component(gross, tax_included=True))
            with self.subTest(gross=gross):
                result = self.price(self.one_point("Allego", offer, audience=""))
                self.assertEqual(None if result is None else result.prices[0].price, price)

    def test_ecomovement_unknown_amount_next_to_a_confirmed_one_is_unknown(self) -> None:
        known = component(0.76, tax_included=True)
        # Net with a rate that is not the German one, so the price including VAT cannot be determined.
        unknown = component(0.64, tax_included=False, taxes=[{"name": "VAT", "percentage": "7"}])
        [night] = [{"price_components": [unknown], "restrictions": {"start_time": "22:00", "end_time": "06:00"}}]
        point = self.one_point(
            "Allego", tariff("1", "datex2_ecomovement", elements=[{"price_components": [known]}, night])
        )
        self.assertEqual((germany._UNKNOWN_TARIFF,), point.tariffs)
        self.assertEqual(self.problems["point: price of Allego differs from the one confirmed on 2027-01-01"], 1)

    def test_end_of_a_confirmed_price_keeps_an_earlier_end(self) -> None:
        change = datetime(2027, 1, 4, 23, tzinfo=UTC)
        for end, expected in (
            ("2026-12-28T00:00:00Z", datetime(2026, 12, 28, tzinfo=UTC)),
            ("2027-03-01T00:00:00Z", change),
            (None, change),
        ):
            offer = tariff("1", "datex2_ecomovement", component(0.69, tax_included=True), end_date_time=end)
            with self.subTest(end=end):
                self.assertEqual(self.one_point("Fastned", offer).tariffs[0].valid_until, expected)

    def test_ecomovement_price_is_unknown_without_a_confirmed_one(self) -> None:
        for reason, operator, net, kw, evse_id in (
            ("operator not listed", "reev GmbH", 0.64, 150, "DE*ALL*E1"),
            ("operator not listed", "Aral pulse", 0.66387, 150, "DE*BPE*E1"),
            ("name only begins alike", "Allego Partner", 0.64, 150, "DE*ALL*E1"),
            ("power class not listed", "TotalEnergies", 0.6639, 100, "DE*TCB*E1"),
            ("power class not listed", "Mer Germany", 0.4874, 49, "DE*MER*E1"),
            ("price of a customer", "TotalEnergies", 0.6639, 300, "DE*DES*E1"),
            ("an offer at some sites", "Vattenfall InCharge", 0.3277, 150, "DE*VAT*E1"),
            ("minimum is not in the source", "ORLEN Deutschland", 0.5798, 150, "DE*ODE*E1"),
        ):
            with self.subTest(reason, operator=operator):
                self.assertIsNone(self.priced(net, operator, kw=kw, evse_id=evse_id))
                self.assertEqual(self.problems["point: price not confirmed by the operator"], 1)

    def test_ecomovement_price_of_another_power_class_is_unknown(self) -> None:
        self.assertIsNone(self.priced(0.5798, "Mer Germany", kw=400))
        self.assertIsNone(self.priced(0.55, "Allego", kw=150))

    def test_confirmed_price_ends_when_the_operator_changes_it(self) -> None:
        before = datetime(2027, 1, 4, 22, 59, tzinfo=UTC)
        after = datetime(2027, 1, 4, 23, tzinfo=UTC)
        self.assertEqual(self.priced(0.5798, "Fastned", now=before), Decimal("0.6900"))
        self.assertIsNone(self.priced(0.5798, "Fastned", now=after))
        self.assertEqual(self.priced(0.64, "Allego", now=after), Decimal("0.7616"))

    def test_announced_confirmed_price_applies_only_from_its_day(self) -> None:
        change = datetime(2027, 1, 4, 23, tzinfo=UTC)
        offer = tariff("1", "datex2_ecomovement", component(0.75, tax_included=True))
        announced = self.one_point("Fastned", offer)
        self.assertEqual(change, announced.tariffs[0].valid_from)
        for now, start in ((datetime(2027, 1, 4, 22, 59, tzinfo=UTC), change), (change, None)):
            result = price_of(announced, now, {})
            assert result is not None
            self.assertEqual([(Decimal("0.75"), start)], [(p.price, p.window.valid_from) for p in result.prices])

    def test_old_and_announced_price_of_a_point_follow_each_other(self) -> None:
        old = raw_tariff("0.69", use=TariffUse.AD_HOC)
        new = replace(raw_tariff("0.75", use=TariffUse.AD_HOC), valid_from=datetime(2027, 1, 4, 23, tzinfo=UTC))
        stated = point(
            old,
            new,
            source="ocpdb",
            sub_source="datex2_ecomovement",
            operator="Fastned",
            current=Current.DC,
            power_kw=300,
        )
        [once] = with_current_rules([stated], Counter())
        self.assertEqual([once], list(with_current_rules([once], Counter())))
        for day, price in ((4, "0.69"), (5, "0.75")):
            result = price_of(once, datetime(2027, 1, day, 12, tzinfo=UTC), {})
            assert result is not None
            self.assertEqual(Decimal(price), result.prices[0].price)

    def test_confirmed_price_stated_only_for_days_with_another_price_is_unknown(self) -> None:
        for amount, limits in (
            (0.69, {"start_date_time": "2027-01-10T00:00:00Z"}),
            (0.75, {"end_date_time": "2027-01-02T00:00:00Z"}),
        ):
            with self.subTest(amount=amount):
                offer = tariff("1", "datex2_ecomovement", component(amount, tax_included=True), **limits)
                self.assertIsNone(self.price(self.one_point("Fastned", offer)))

    def test_former_prices_of_kaufland_are_unknown(self) -> None:
        for net, kw, power_type in ((0.4034, 22, "AC_3_PHASE"), (0.4622, 120, "DC"), (0.4874, 150, "DC")):
            with self.subTest(net=net):
                self.assertIsNone(self.priced(net, "Kaufland", kw=kw, power_type=power_type))

    def test_other_sub_sources_need_no_confirmed_price(self) -> None:
        for source in ("datex2_enbw", "datex2_e_clearing_net"):
            for operator in ("reev GmbH", "Allego", "Vattenfall InCharge"):
                with self.subTest(source=source, operator=operator):
                    self.assertEqual(self.priced(0.5, operator, source=source), Decimal("0.5950"))

    def test_old_price_ends_when_an_announced_change_takes_effect(self) -> None:
        before = datetime(2026, 12, 31, 22, 59, tzinfo=UTC)
        after = datetime(2026, 12, 31, 23, tzinfo=UTC)
        stuttgart = "Stadtwerke Stuttgart GmbH"
        for power_type, old, new in (("AC_3_PHASE", "0.49", "0.52"), ("DC", "0.59", "0.62")):
            for source in ("datex2_chargecloud", "datex2_e_clearing_net"):
                with self.subTest(power_type=power_type, source=source):
                    options = {"power_type": power_type, "source": source}
                    net = float(Decimal(old) / Decimal("1.19"))
                    self.assertEqual(self.priced(net, stuttgart, now=before, **options), Decimal(old))
                    self.assertIsNone(self.priced(net, stuttgart, now=after, **options))
                    net = float(Decimal(new) / Decimal("1.19"))
                    self.assertEqual(self.priced(net, stuttgart, now=after, **options), Decimal(new))

    def test_announced_change_concerns_only_its_operator(self) -> None:
        after = datetime(2027, 1, 1, 12, tzinfo=UTC)
        partner = "Flughafen Stuttgart Gesellschaft mit beschränkter Haftung"
        self.assertEqual(self.priced(0.4958, partner, source="datex2_chargecloud", now=after), Decimal("0.5900"))

    def test_announced_change_applies_to_an_earlier_result_used_again(self) -> None:
        source = "datex2_chargecloud"
        offer = tariff("1", source, component(0.59, tax_included=True))
        [point] = self.read(
            tariffs=[offer],
            associations=[association("1", source, "1001")],
            locations={source: [location("L1", source, operator_name="Stadtwerke Stuttgart GmbH")]},
        )
        # As stored by a run from before the rule existed.
        stored = replace(point, tariffs=tuple(replace(t, valid_until=None) for t in point.tariffs))
        problems: Counter[str] = Counter()
        [again] = with_current_rules([stored], problems)
        self.assertEqual(again, point)
        self.assertEqual(list(with_current_rules([again], problems)), [again])
        self.assertIsNotNone(price_of(again, datetime(2026, 12, 31, 12, tzinfo=UTC), {}))
        self.assertIsNone(price_of(again, datetime(2027, 1, 1, 12, tzinfo=UTC), {}))

    def test_ewe_prices_are_unknown(self) -> None:
        for operator, evse_id in (("DE*EWE", "DE*EWE*E1"), ("EWE Go", "DE*XXX*E1"), ("Some name", "DE*EWE*E1")):
            with self.subTest(operator=operator, evse_id=evse_id):
                self.assertIsNone(self.priced(0.7143, operator, evse_id=evse_id, source="datex2_ewe"))
                self.assertEqual(self.problems["point: price of EWE Go doubted"], 1)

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

    def test_rules_apply_to_points_of_an_earlier_run(self) -> None:
        def old(name: str, operator: str, sub_source: str, price: str, **fields: Any) -> ChargingPoint:
            return point(
                raw_tariff(price, use=TariffUse.AD_HOC),
                source="ocpdb",
                sub_source=sub_source,
                point_id=name,
                operator=operator,
                current=Current.DC,
                power_kw=300,
                **fields,
            )

        points = [
            old("confirmed", "Allego", "datex2_ecomovement", "0.77"),
            old("not confirmed", "reev GmbH", "datex2_ecomovement", "0.77"),
            old("differs", "Allego", "datex2_ecomovement", "0.90"),
            old("limited", "Fastned", "datex2_ecomovement", "0.69"),
            old("doubted", "Aral pulse", "datex2_enbw", "0.79"),
            old("surcharged", "Someone", "datex2_e_clearing_net", "0.62", evse_id="DE*GFX*E1"),
            old("other", "Someone", "datex2_enbw", "0.59"),
            old("abroad", "Someone", "datex2_enbw", "0.59", latitude=38.59, longitude=-7.91),
        ]
        problems: Counter[str] = Counter()
        until = datetime(2027, 1, 1).date()
        limited = tuple(
            c._replace(until=until) if c.operator == "Fastned" else c for c in germany._CONFIRMED_PRICES
        )
        with patch.object(germany, "_CONFIRMED_PRICES", limited):
            once = list(germany.with_current_rules(points, problems))
            self.assertEqual(once, list(germany.with_current_rules(once, Counter())))
        self.assertEqual([p.point_id for p in once], [p.point_id for p in points][:-1])
        self.assertEqual([p.point_id for p in once if self.price(p)], ["confirmed", "limited", "other"])
        self.assertIsNotNone(once[3].tariffs[0].valid_until)
        self.assertEqual(problems["point: position not in Germany"], 1)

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

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(germany, "urlopen", side_effect=fake_urlopen),
            self.assertLogs("ev_price_data.ocpdb"),
        ):
            tariffs, associations, locations = download_files(
                Path(directory),
                sub_sources=("datex2_enbw",),
                pause_seconds=60,
                sleep=sleeps.append,
            )

        self.assertEqual(len(tariffs), 2)
        self.assertEqual(len(associations), 1)
        self.assertEqual(len(locations["datex2_enbw"]), 1)
        self.assertEqual(sleeps[0], 120.0)
        self.assertEqual(sleeps[1:], [60, 60, 60])
        self.assertIn("source_uid=datex2_enbw", calls[-1])

    def rate_limited(
        self, retry_after: str | None, clock: Any, status: int = 429
    ) -> tuple[list[str], list[float]]:
        """The requests and pauses until a download that only gets this status gives up."""
        calls: list[str] = []
        sleeps: list[float] = []

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            calls.append(request.full_url)
            if len(calls) > 50:
                raise AssertionError("does not give up")
            headers = {} if retry_after is None else {"Retry-After": retry_after}
            raise HTTPError(request.full_url, status, "Refused", headers, None)  # type: ignore[arg-type]

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(germany, "urlopen", side_effect=fake_urlopen),
            self.assertRaises(DownloadError),
            self.assertLogs("ev_price_data.ocpdb"),
        ):
            download_files(Path(directory), sleep=sleeps.append, clock=lambda: clock(sleeps))
        return calls, sleeps

    def test_download_does_not_wait_longer_than_an_hour(self) -> None:
        # Much less than the time for all pages, so only the limit for one pause applies.
        for retry_after in ("3601", "7200"):
            with self.subTest(retry_after=retry_after):
                calls, sleeps = self.rate_limited(retry_after, lambda _: 0.0)
                self.assertEqual((1, []), (len(calls), sleeps))

    def test_download_gives_up_at_its_deadline(self) -> None:
        # Each request takes so long that only one pause still fits before the end.
        calls, sleeps = self.rate_limited(None, lambda sleeps: len(sleeps) * (germany.MAX_DOWNLOAD_SECONDS - 61.0))
        self.assertEqual((2, [60.0]), (len(calls), sleeps))

    def test_download_survives_a_long_block(self) -> None:
        # Until the deadline, with the pauses as the only time that passes.
        calls, sleeps = self.rate_limited(None, sum)
        self.assertEqual((16, [60, 120, 300, 600] + [1200] * 11), (len(calls), sleeps))
        # A pause that the server states is respected.
        self.assertEqual({1800.0}, set(self.rate_limited("1800", sum)[1]))

    def test_download_repeats_other_failures_only_a_few_times(self) -> None:
        calls, sleeps = self.rate_limited(None, sum, status=503)
        self.assertEqual((4, [5, 10, 20]), (len(calls), sleeps))

    def download(self, answers: list[Any], **options: Any) -> tuple[list[float], list[bytes], list[str]]:
        """Downloads with the answers in the given order, then with empty pages.

        An answer is the response or the error. Returns the pauses, the written pages and the log lines.
        """
        sleeps: list[float] = []
        self.requests: list[Any] = []

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            self.requests.append(request)
            answer = answers.pop(0) if answers else _FakeResponse(page([]).encode())
            if isinstance(answer, BaseException):
                raise answer
            return answer

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(germany, "urlopen", side_effect=fake_urlopen),
            self.assertLogs("ev_price_data.ocpdb") as logs,
        ):
            tariffs, associations, _ = download_files(
                Path(directory), sub_sources=(), sleep=sleeps.append, clock=lambda: 0.0, **options
            )
            written = [path.read_bytes() for path in tariffs + associations]
        return sleeps, written, [record.getMessage() for record in logs.records]

    def refused(self, headers: dict[str, str] | None = None, body: bytes = b"", status: int = 429) -> HTTPError:
        return HTTPError("url", status, "Refused", headers or {}, io.BytesIO(body))  # type: ignore[arg-type]

    def download_parts(self, answer: Any, seconds_per_request: float = 1) -> tuple[Any, list[str], str]:
        """Downloads three sub-sources of two pages each. Returns the result, the requests and the log.

        `answer` gets the sub-source, or the endpoint if there is none, and the offset. It returns None for
        the usual answer.
        """
        requests: list[str] = []
        now = 0.0

        def sleep(seconds: float) -> None:
            nonlocal now
            now += seconds

        def fake_urlopen(request: Any, timeout: float = 0) -> _FakeResponse:
            nonlocal now
            now += seconds_per_request
            path, _, query = request.full_url.removeprefix(germany.BASE_URL + "/").partition("?")
            values = dict(pair.split("=") for pair in query.split("&"))
            name, offset = values.get("source_uid", path), int(values["offset"])
            requests.append(f"{name} {offset}")
            special = answer(name, offset)
            if isinstance(special, BaseException):
                raise special
            body = {"items": [{}] * 1000, "total_count": 1500, "next_offset": 1000}
            if offset:
                body = {"items": [{}] * 500, "total_count": 1500}
            return _FakeResponse(json.dumps(special or body).encode())

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(germany, "urlopen", side_effect=fake_urlopen),
            self.assertLogs("ev_price_data.ocpdb") as logs,
        ):
            _, _, locations = download_files(
                Path(directory), sub_sources=("a", "b", "c"), sleep=sleep, clock=lambda: now
            )
        return locations, requests, "\n".join(record.getMessage() for record in logs.records)

    def test_complete_sub_sources_survive_the_end_of_the_time(self) -> None:
        # Blocked from the second page of "b" on, until the time is over.
        blocked = lambda name, offset: self.refused() if (name, offset) == ("b", 1000) else None
        locations, requests, log = self.download_parts(blocked)
        self.assertEqual(["a", "b", "c"], list(locations))
        self.assertEqual(2, len(locations["a"]))
        for name in ("b", "c"):
            self.assertIsInstance(locations[name], germany.DownloadGivenUp)
        self.assertNotIn("c 0", requests)
        self.assertIn("complete: a; not complete: b (failed after 1 pages: ", log)
        self.assertIn("not finished within 14400 s), c (not started)", log)
        self.assertIn("download ended with a part of the sub-sources: 7 pages", log)

    def test_sub_source_whose_last_page_arrives_at_the_end_of_the_time_is_complete(self) -> None:
        # The time ends with the last page of "a", so there is none left for the pause before "b".
        locations, requests, _ = self.download_parts(lambda *_: None, (germany.MAX_DOWNLOAD_SECONDS - 25) / 6)
        self.assertEqual("a 1000", requests[-1])
        self.assertEqual(2, len(locations["a"]))
        self.assertIsInstance(locations["b"], germany.DownloadGivenUp)

    def test_next_sub_source_is_read_after_one_that_failed(self) -> None:
        for name, answer in (
            ("missing", self.refused(status=404)),
            ("server error", self.refused(status=503)),
            ("unreadable", {"items": None}),
            ("fewer items than stated", {"items": [{}], "total_count": 1500}),
        ):
            with self.subTest(name):
                locations, _, log = self.download_parts(lambda n, o: answer if (n, o) == ("b", 1000) else None)
                self.assertIsInstance(locations["b"], Exception)
                self.assertEqual([2, 2], [len(locations[n]) for n in ("a", "c")])
                self.assertRegex(log, r"complete: a, c; not complete: b \(failed after [12] pages: ")

    def test_server_that_asks_for_a_long_pause_is_not_asked_for_the_next_sub_source(self) -> None:
        refused = self.refused({"Retry-After": "3601"})
        locations, requests, _ = self.download_parts(lambda name, _: refused if name == "b" else None)
        self.assertEqual("b 0", requests[-1])
        self.assertIsInstance(locations["c"], germany.DownloadGivenUp)

    def test_nothing_is_used_without_all_tariffs_and_associations(self) -> None:
        for endpoint in ("tariffs", "tariff-associations"):
            for name, answer, error in (
                ("refused", self.refused(status=404), DownloadError),
                ("fewer items than stated", {"items": [{}], "total_count": 1500}, ValueError),
            ):
                with self.subTest(endpoint, answer=name), self.assertRaises(error):
                    self.download_parts(lambda n, o: answer if (n, o) == (endpoint, 1000) else None)

    def test_page_pause_is_short(self) -> None:
        self.assertEqual([5], self.download([])[0])

    def test_download_waits_longer_after_each_429(self) -> None:
        sleeps = self.download([self.refused() for _ in range(6)])[0]
        self.assertEqual([60, 120, 300, 600, 1200, 1200, 5], sleeps)

    def test_waits_start_again_at_the_next_page(self) -> None:
        more = _FakeResponse(page([{"id": "1"}], next_offset=1000).encode())
        sleeps = self.download([self.refused(), self.refused(), more, self.refused()])[0]
        self.assertEqual([60, 120, 5, 60, 5], sleeps)

    def test_short_retry_after_is_not_shorter_than_the_page_pause(self) -> None:
        sleeps = self.download([self.refused({"Retry-After": "0"}), self.refused({"Retry-After": "30"})])[0]
        self.assertEqual([5, 30, 5], sleeps)

    def test_reads_gzip_and_plain_answers(self) -> None:
        body = page([]).encode()
        packed = _FakeResponse(gzip.compress(body))
        packed.headers["Content-Encoding"] = "gzip"
        written = self.download([packed, _FakeResponse(body)])[1]
        self.assertEqual([body, body], written)
        self.assertEqual("gzip", self.requests[0].get_header("Accept-encoding"))

    def test_repeats_a_broken_gzip_answer(self) -> None:
        body = page([]).encode()
        complete = gzip.compress(body)
        for name, broken in (
            ("truncated", complete[:-5]),
            ("corrupt", complete[:10] + b"\xff" * 20),
            ("not gzip", body),
        ):
            with self.subTest(name):
                answer = _FakeResponse(broken)
                answer.headers["Content-Encoding"] = "gzip"
                sleeps, written, lines = self.download([answer])
                self.assertEqual([5, 5], sleeps)
                self.assertEqual([body, body], written)
                self.assertIn("broken gzip answer", lines[0])

    def test_logs_pages_and_the_end(self) -> None:
        answer = _FakeResponse(page([{"id": "1"}]).encode())
        answer.headers["X-Total-Count"] = "1"
        lines = self.download([answer])[2]
        self.assertIn("page 1, tariffs offset 0: 1 items (query total 1)", lines[0])
        self.assertIn("page 2, tariff-associations offset 0: 0 items (query total not stated)", lines[1])
        self.assertIn("download complete: 2 pages", lines[2])

    def test_logs_what_the_server_said_with_429(self) -> None:
        headers = {
            "Retry-After": "90",
            "X-Retry-In": "1m30s",
            "RateLimit-Remaining": "0",
            "Server": "nginx",
            "Via": "1.1 proxy",
            "Set-Cookie": "secret",
            "Content-Encoding": "gzip",
        }
        body = gzip.compress(b"Too many\nrequests " + b"x" * 400)
        lines = self.download([self.refused(headers, body)])[2]
        for part in (
            "page 1, tariffs offset 0: HTTP 429, Retry-After 90",
            "X-Retry-In: 1m30s",
            "RateLimit-Remaining: 0",
            "Server: nginx",
            "Via: 1.1 proxy",
            "Too many requests xxx",
            "waiting 90 s, next attempt at ",
            " UTC",
        ):
            self.assertIn(part, lines[0])
        self.assertNotIn("\n", lines[0])
        self.assertNotIn("secret", lines[0])
        self.assertNotIn("x" * 300, lines[0])
        self.assertIn("1 answers with HTTP 429, 90 s waited", lines[-1])


if __name__ == "__main__":
    unittest.main()
