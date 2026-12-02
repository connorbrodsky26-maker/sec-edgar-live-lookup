"""Live integration tests against real public SEC EDGAR APIs (isolated with @pytest.mark.live)."""

from __future__ import annotations

import time

import pytest

from src.main import execute_sec_lookup
from src.models import ActorInput

pytestmark = pytest.mark.live


async def test_live_aapl_filings_and_xbrl_under_4s() -> None:
    inp = ActorInput(
        ticker_or_cik="AAPL",
        include_financials=True,
        limit=10,
    )
    started = time.perf_counter()
    result = await execute_sec_lookup(inp)
    elapsed = time.perf_counter() - started

    assert elapsed < 4.0, (
        f"Live AAPL SEC EDGAR lookup took {elapsed:.2f}s (> 4.0s): {result.diagnostics}"
    )
    assert result.cik == "0000320193"
    assert result.ticker == "AAPL"
    assert "apple" in result.company_name.lower()
    assert len(result.records) >= 1
    assert all(r.form in {"10-K", "10-Q", "8-K"} for r in result.records)
    assert result.records[0].key_financials is not None
    assert all(r.key_financials is None for r in result.records[1:])
    assert all(r.document_url.startswith("https://www.sec.gov/Archives/edgar/data/320193/") for r in result.records)
    assert result.key_financials is not None
    assert result.key_financials.Assets is not None
    assert result.key_financials.Assets.annual is not None
    assert result.key_financials.NetIncomeLoss is not None
    assert result.key_financials.NetIncomeLoss.annual is not None


async def test_live_nvda_direct_cik_under_4s() -> None:
    inp = ActorInput(
        ticker_or_cik="0001045810",
        form_types=["10-K", "10-Q", "8-K"],
        include_financials=True,
        limit=5,
    )
    started = time.perf_counter()
    result = await execute_sec_lookup(inp)
    elapsed = time.perf_counter() - started

    assert elapsed < 4.0, (
        f"Live NVDA CIK lookup took {elapsed:.2f}s (> 4.0s): {result.diagnostics}"
    )
    assert result.cik == "0001045810"
    assert result.ticker == "NVDA"
    assert len(result.records) >= 1
    assert result.key_financials is not None
    assert result.key_financials.Revenues is not None
