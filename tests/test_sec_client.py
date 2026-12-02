"""Offline unit tests for SEC ticker-to-CIK resolution and submissions parsing."""

from __future__ import annotations

import httpx
import pytest

from src.cache import default_cache
from src.sec_client import (
    SecEdgarError,
    TickerNotFoundError,
    build_ticker_index,
    fetch_company_submissions,
    format_8k_item_descriptions,
    parse_recent_filings,
    resolve_ticker_or_cik,
)
from src.utils import SEC_USER_AGENT, create_http_client
from tests.conftest import load_json_fixture


class TestTickerResolver:
    async def test_resolves_ticker_zero_pads_cik_and_caches_24h(self) -> None:
        tickers_fixture = load_json_fixture("company_tickers.json")
        request_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal request_count
            request_count += 1
            assert request.headers.get("User-Agent") == SEC_USER_AGENT
            return httpx.Response(200, json=tickers_fixture)

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            first = await resolve_ticker_or_cik("aapl", client, cache=default_cache)
            second = await resolve_ticker_or_cik("NVDA", client, cache=default_cache)
            brk = await resolve_ticker_or_cik("BRK.B", client, cache=default_cache)

        assert request_count == 1  # Second & third lookups served from 24h TTL cache
        assert first.cik == "0000320193"
        assert first.ticker == "AAPL"
        assert first.company_name == "Apple Inc."
        assert first.cache_hit is False

        assert second.cik == "0001045810"
        assert second.ticker == "NVDA"
        assert second.cache_hit is True

        assert brk.cik == "0001067983"
        assert brk.ticker == "BRK-B"

    async def test_direct_cik_zero_pads_without_network_call(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError("Direct CIK should not trigger a company_tickers.json request")

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            resolved = await resolve_ticker_or_cik("320193", client, cache=default_cache)
            resolved_prefixed = await resolve_ticker_or_cik("CIK1045810", client, cache=default_cache)

        assert resolved.cik == "0000320193"
        assert resolved_prefixed.cik == "0001045810"

    async def test_invalid_ticker_raises_with_suggestions(self) -> None:
        tickers_fixture = load_json_fixture("company_tickers.json")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=tickers_fixture)

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(TickerNotFoundError) as exc_info:
                await resolve_ticker_or_cik("APPL", client, cache=default_cache)

        assert exc_info.value.status_code == 404
        assert "AAPL" in str(exc_info.value)

    async def test_build_ticker_index_handles_list_and_invalid_payload(self) -> None:
        idx = build_ticker_index([{"cik_str": 320193, "ticker": "aapl", "title": "Apple Inc."}])
        assert idx["AAPL"]["cik"] == "0000320193"

        with pytest.raises(SecEdgarError):
            build_ticker_index("invalid")


class TestSubmissionsFetchAndParse:
    async def test_fetch_submissions_handles_success_404_and_500(self) -> None:
        sub_fixture = load_json_fixture("submissions_aapl.json")

        def handler(request: httpx.Request) -> httpx.Response:
            assert request.headers.get("User-Agent") == SEC_USER_AGENT
            if request.url.path.endswith("CIK0000320193.json"):
                return httpx.Response(200, json=sub_fixture)
            if request.url.path.endswith("CIK0009999999.json"):
                return httpx.Response(404, json={"error": "not found"})
            return httpx.Response(500, text="server error")

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            payload = await fetch_company_submissions("320193", client)
            assert payload["name"] == "Apple Inc."

            with pytest.raises(TickerNotFoundError) as exc_404:
                await fetch_company_submissions("9999999", client)
            assert exc_404.value.status_code == 404

            with pytest.raises(SecEdgarError) as exc_500:
                await fetch_company_submissions("1111111", client)
            assert exc_500.value.status_code == 500

    def test_parse_recent_filings_filters_forms_date_and_constructs_urls(self) -> None:
        sub_fixture = load_json_fixture("submissions_aapl.json")

        records, total, ticker, company = parse_recent_filings(
            sub_fixture,
            cik10="0000320193",
            form_types=["8-K", "10-K", "10-Q", "4"],
            date_from="2025-01-01",
            limit=10,
        )
        assert ticker == "AAPL"
        assert company == "Apple Inc."
        assert total == 4  # Excludes 2024-11-01 10-K and 2024-01-12 DEF 14A
        assert len(records) == 4
        assert [r["form"] for r in records] == ["10-Q", "10-Q", "4", "8-K"]
        assert records[0]["form_items"] == []
        assert records[3]["form_items"] == ["2.02", "9.01"]
        assert records[3]["description"] == (
            "8-K — 2.02: Results of Operations and Financial Condition; "
            "9.01: Financial Statements and Exhibits"
        )
        assert records[0]["document_url"] == (
            "https://www.sec.gov/Archives/edgar/data/320193/"
            "000032019325000073/aapl-20250628.htm"
        )
        assert records[2]["document_url"] == (
            "https://www.sec.gov/Archives/edgar/data/320193/"
            "000032019325000050/xslF345X05/wk-form4_1744755000.xml"
        )

    def test_parse_recent_filings_8k_items_csv_custom_desc_and_default_excludes_form4(
        self,
    ) -> None:
        sub_fixture = load_json_fixture("submissions_aapl.json")

        # Default core forms exclude Form 4 so insider trades do not crowd out 10-K/10-Q/8-K
        core_records, core_total, _, _ = parse_recent_filings(
            sub_fixture,
            cik10="0000320193",
            form_types=["10-K", "10-Q", "8-K"],
            limit=10,
        )
        assert core_total == 4
        assert all(r["form"] != "4" for r in core_records)

        # Verify 8-K item parsing for comma-separated strings, custom descriptions, and unknown codes
        custom_sub = {
            "cik": "320193",
            "name": "Apple Inc.",
            "tickers": ["AAPL"],
            "filings": {
                "recent": {
                    "accessionNumber": [
                        "0000320193-25-000101",
                        "0000320193-25-000102",
                    ],
                    "filingDate": ["2025-09-10", "2025-09-01"],
                    "reportDate": ["2025-09-09", "2025-09-01"],
                    "form": ["8-K", "8-K/A"],
                    "primaryDocument": ["doc1.htm", "doc2.htm"],
                    "primaryDocDescription": ["Current Report on Executive Change", "8-K/A"],
                    "items": ["1.01, 5.02, 7.01, 8.01", ["9.99"]],
                }
            },
        }
        parsed, _, _, _ = parse_recent_filings(
            custom_sub,
            cik10="0000320193",
            form_types=["8-K", "8-K/A"],
            limit=5,
        )
        assert parsed[0]["form_items"] == ["1.01", "5.02", "7.01", "8.01"]
        assert parsed[0]["description"] == (
            "Current Report on Executive Change ("
            "1.01: Entry into a Material Definitive Agreement; "
            "5.02: Departure/Election of Directors or Officers; "
            "7.01: Regulation FD Disclosure; "
            "8.01: Other Events)"
        )
        assert parsed[1]["form_items"] == ["9.99"]
        assert parsed[1]["description"] == "8-K/A — Item 9.99"
        assert format_8k_item_descriptions([]) is None

    def test_parse_recent_filings_respects_limit_and_form_only_filter(self) -> None:
        sub_fixture = load_json_fixture("submissions_aapl.json")

        records, total, _, _ = parse_recent_filings(
            sub_fixture,
            cik10="0000320193",
            form_types=["10-K", "10-Q"],
            limit=2,
        )
        assert total == 3
        assert len(records) == 2
        assert all(r["form"] in {"10-K", "10-Q"} for r in records)
