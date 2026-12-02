"""Offline unit tests for compact US-GAAP XBRL concept extraction in src/xbrl.py."""

from __future__ import annotations

import httpx

from src.utils import SEC_USER_AGENT, create_http_client
from src.xbrl import (
    REVENUE_FALLBACK_CONCEPT,
    REVENUE_FALLBACK_CONCEPTS,
    XBRL_CONCEPTS,
    fetch_key_financials,
    fetch_single_concept,
    parse_company_concept,
)
from tests.conftest import load_json_fixture


class TestXbrlParsing:
    def test_parse_flow_concept_prefers_full_year_and_single_quarter(self) -> None:
        rev_fixture = load_json_fixture("xbrl_revenues.json")
        parsed = parse_company_concept("Revenues", rev_fixture)

        assert parsed["concept"] == "Revenues"
        assert parsed["annual"] is not None
        assert parsed["annual"]["value"] == 391035000000
        assert parsed["annual"]["form"] == "10-K"
        assert parsed["annual"]["end_date"] == "2024-09-28"

        # Fixture has both 9-month YTD ($313.695B) and 3-month Q3 ($94.036B) ending 2025-06-28;
        # extractor must prefer the single-quarter 3-month figure.
        assert parsed["quarterly"] is not None
        assert parsed["quarterly"]["value"] == 94036000000
        assert parsed["quarterly"]["form"] == "10-Q"
        assert parsed["quarterly"]["start_date"] == "2025-03-30"
        assert parsed["quarterly"]["end_date"] == "2025-06-28"

    def test_parse_instant_balance_sheet_concept(self) -> None:
        assets_fixture = load_json_fixture("xbrl_assets.json")
        parsed = parse_company_concept("Assets", assets_fixture)

        assert parsed["concept"] == "Assets"
        assert parsed["annual"]["value"] == 364980000000
        assert parsed["annual"]["start_date"] is None
        assert parsed["quarterly"]["value"] == 331495000000


class TestXbrlConcurrentFetch:
    async def test_fetch_key_financials_all_four_concepts_concurrently(self) -> None:
        fixtures = {
            "Revenues": load_json_fixture("xbrl_revenues.json"),
            "NetIncomeLoss": load_json_fixture("xbrl_net_income_loss.json"),
            "Assets": load_json_fixture("xbrl_assets.json"),
            "CashAndCashEquivalentsAtCarryingValue": load_json_fixture("xbrl_cash.json"),
        }
        seen_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers.get("User-Agent") == SEC_USER_AGENT
            seen_paths.append(request.url.path)
            for concept, payload in fixtures.items():
                if request.url.path.endswith(f"/us-gaap/{concept}.json"):
                    return httpx.Response(200, json=payload)
            return httpx.Response(404, json={"error": "not found"})

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            financials, diagnostics = await fetch_key_financials("320193", client)

        assert len(seen_paths) == 4
        assert set(financials.keys()) == set(XBRL_CONCEPTS)
        assert financials["Revenues"]["annual"]["value"] == 391035000000  # type: ignore[index]
        assert financials["NetIncomeLoss"]["quarterly"]["value"] == 23434000000  # type: ignore[index]
        assert financials["Assets"]["annual"]["value"] == 364980000000  # type: ignore[index]
        assert (
            financials["CashAndCashEquivalentsAtCarryingValue"]["quarterly"]["value"]  # type: ignore[index]
            == 36269000000
        )
        assert all(d["status"] == "ok" for d in diagnostics)

    async def test_revenues_404_uses_asc606_fallback_and_pure_404_returns_empty(self) -> None:
        rev_fixture = load_json_fixture("xbrl_revenues.json")
        rev_fallback = dict(rev_fixture, tag=REVENUE_FALLBACK_CONCEPT)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith(f"/us-gaap/{REVENUE_FALLBACK_CONCEPT}.json"):
                return httpx.Response(200, json=rev_fallback)
            return httpx.Response(404, json={"error": "not found"})

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            rev_metric, rev_diag = await fetch_single_concept("0000320193", "Revenues", client)
            assets_metric, assets_diag = await fetch_single_concept("0000320193", "Assets", client)

        assert rev_metric is not None
        assert rev_metric["concept"] == REVENUE_FALLBACK_CONCEPT
        assert rev_diag["status"] == "ok"

        assert assets_metric is None
        assert assets_diag["status"] == "empty"

    async def test_stale_revenues_upgrades_to_asc606_concept(self) -> None:
        stale_rev = {
            "cik": 320193,
            "tag": "Revenues",
            "units": {
                "USD": [
                    {
                        "start": "2017-10-01",
                        "end": "2018-09-29",
                        "val": 265595000000,
                        "form": "10-K",
                        "fy": 2018,
                        "fp": "FY",
                        "filed": "2018-11-05",
                    }
                ]
            },
        }
        fresh_rev = dict(load_json_fixture("xbrl_revenues.json"), tag=REVENUE_FALLBACK_CONCEPT)
        net_income = load_json_fixture("xbrl_net_income_loss.json")
        assets = load_json_fixture("xbrl_assets.json")
        cash = load_json_fixture("xbrl_cash.json")

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/Revenues.json"):
                return httpx.Response(200, json=stale_rev)
            if path.endswith(f"/{REVENUE_FALLBACK_CONCEPT}.json"):
                return httpx.Response(200, json=fresh_rev)
            if path.endswith("/NetIncomeLoss.json"):
                return httpx.Response(200, json=net_income)
            if path.endswith("/Assets.json"):
                return httpx.Response(200, json=assets)
            if path.endswith("/CashAndCashEquivalentsAtCarryingValue.json"):
                return httpx.Response(200, json=cash)
            return httpx.Response(404)

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            financials, _ = await fetch_key_financials("0000320193", client)

        assert financials["Revenues"] is not None
        assert financials["Revenues"]["concept"] == REVENUE_FALLBACK_CONCEPT
        assert financials["Revenues"]["annual"]["value"] == 391035000000

    async def test_ordered_revenue_fallbacks_support_banks_and_legacy_filers(self) -> None:
        assert REVENUE_FALLBACK_CONCEPTS == (
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            "SalesRevenueNet",
            "InterestAndDividendIncomeOperating",
            "RevenuesNetOfInterestExpense",
        )

        # Case 1: Bank filer where Revenues and ASC 606/SalesRevenueNet 404,
        # hitting InterestAndDividendIncomeOperating in ordered fallback list.
        bank_rev = dict(
            load_json_fixture("xbrl_revenues.json"),
            tag="InterestAndDividendIncomeOperating",
        )
        seen_tags: list[str] = []

        def bank_handler(request: httpx.Request) -> httpx.Response:
            tag = request.url.path.rsplit("/", 1)[-1].removesuffix(".json")
            seen_tags.append(tag)
            if tag == "InterestAndDividendIncomeOperating":
                return httpx.Response(200, json=bank_rev)
            return httpx.Response(404, json={"error": "not found"})

        async with create_http_client(transport=httpx.MockTransport(bank_handler)) as client:
            metric, diag = await fetch_single_concept("0000019617", "Revenues", client)

        assert metric is not None
        assert metric["concept"] == "InterestAndDividendIncomeOperating"
        assert diag["status"] == "ok"
        assert seen_tags == [
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            "SalesRevenueNet",
            "InterestAndDividendIncomeOperating",
        ]

        # Case 2: Stale Revenues upgrades through ordered fallbacks to RevenuesNetOfInterestExpense
        stale_rev = {
            "cik": 19617,
            "tag": "Revenues",
            "units": {
                "USD": [
                    {
                        "start": "2017-01-01",
                        "end": "2017-12-31",
                        "val": 100000000000,
                        "form": "10-K",
                        "fy": 2017,
                        "fp": "FY",
                        "filed": "2018-02-27",
                    }
                ]
            },
        }
        fresh_bank_rev = dict(
            load_json_fixture("xbrl_revenues.json"),
            tag="RevenuesNetOfInterestExpense",
        )
        net_income = load_json_fixture("xbrl_net_income_loss.json")
        assets = load_json_fixture("xbrl_assets.json")
        cash = load_json_fixture("xbrl_cash.json")

        def stale_bank_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/Revenues.json"):
                return httpx.Response(200, json=stale_rev)
            if path.endswith("/RevenuesNetOfInterestExpense.json"):
                return httpx.Response(200, json=fresh_bank_rev)
            if path.endswith("/NetIncomeLoss.json"):
                return httpx.Response(200, json=net_income)
            if path.endswith("/Assets.json"):
                return httpx.Response(200, json=assets)
            if path.endswith("/CashAndCashEquivalentsAtCarryingValue.json"):
                return httpx.Response(200, json=cash)
            return httpx.Response(404)

        async with create_http_client(transport=httpx.MockTransport(stale_bank_handler)) as client:
            financials, diags = await fetch_key_financials("0000019617", client)

        assert financials["Revenues"] is not None
        assert financials["Revenues"]["concept"] == "RevenuesNetOfInterestExpense"
        assert any(d["endpoint"] == "XBRL:RevenuesNetOfInterestExpense" for d in diags)

    async def test_handles_timeout_http_403_and_invalid_json_gracefully(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/Revenues.json"):
                raise httpx.ReadTimeout("slow xbrl")
            if request.url.path.endswith("/Assets.json"):
                return httpx.Response(403, text="forbidden")
            if request.url.path.endswith("/NetIncomeLoss.json"):
                return httpx.Response(200, text="not-json")
            return httpx.Response(500, text="server error")

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            financials, diagnostics = await fetch_key_financials("0000320193", client)

        assert all(v is None for v in financials.values())
        diag_map = {d["endpoint"]: d["status"] for d in diagnostics}
        assert diag_map["XBRL:Revenues"] == "degraded"
        assert diag_map["XBRL:Assets"] == "degraded"
        assert diag_map["XBRL:NetIncomeLoss"] == "error"
        assert diag_map["XBRL:CashAndCashEquivalentsAtCarryingValue"] == "error"
