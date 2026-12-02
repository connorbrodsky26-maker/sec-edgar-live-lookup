"""Unit tests for Pydantic v2 models and validators in src/models.py."""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from src.models import (
    DEFAULT_FORM_TYPES,
    ActorInput,
    KeyFinancials,
    RunSummary,
    SecFilingRecord,
    XbrlFact,
    XbrlMetric,
    make_uid,
)


class TestActorInput:
    def test_defaults_and_ticker_normalization(self) -> None:
        inp = ActorInput(ticker_or_cik="  aapl ")
        assert inp.ticker_or_cik == "AAPL"
        assert inp.form_types == ["10-K", "10-Q", "8-K"]
        assert inp.form_types == DEFAULT_FORM_TYPES
        assert "4" not in inp.form_types
        assert inp.include_financials is True
        assert inp.attach_financials_to_all_rows is False
        assert inp.date_from is None
        assert inp.limit == 10

    def test_form_types_dedup_uppercase_and_csv(self) -> None:
        inp = ActorInput(
            ticker_or_cik="NVDA",
            form_types=["10-k", "8-K", "10-K", " 4 "],
            include_financials=False,
            attach_financials_to_all_rows=True,
            date_from="2024-01-15",
            limit=25,
        )
        assert inp.form_types == ["10-K", "8-K", "4"]
        assert inp.include_financials is False
        assert inp.attach_financials_to_all_rows is True
        assert inp.date_from == "2024-01-15"
        assert inp.limit == 25

        csv_inp = ActorInput(ticker_or_cik="MSFT", form_types="10-k, 10-q, 10-k")
        assert csv_inp.form_types == ["10-K", "10-Q"]

        none_forms = ActorInput(ticker_or_cik="MSFT", form_types=None)
        assert none_forms.form_types == DEFAULT_FORM_TYPES

    def test_rejects_missing_or_blank_ticker_or_cik(self) -> None:
        with pytest.raises(ValidationError):
            ActorInput()  # type: ignore[call-arg]
        with pytest.raises(ValidationError):
            ActorInput(ticker_or_cik="   ")

    def test_rejects_invalid_form_types_and_dates_and_limits(self) -> None:
        with pytest.raises(ValidationError):
            ActorInput(ticker_or_cik="AAPL", form_types=123)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            ActorInput(ticker_or_cik="AAPL", date_from="01/15/2024")
        with pytest.raises(ValidationError):
            ActorInput(ticker_or_cik="AAPL", date_from="2024-02-30")
        with pytest.raises(ValidationError):
            ActorInput(ticker_or_cik="AAPL", limit=0)
        with pytest.raises(ValidationError):
            ActorInput(ticker_or_cik="AAPL", limit=51)

    def test_ignores_extra_fields_for_mcp_resilience(self) -> None:
        inp = ActorInput(ticker_or_cik="AAPL", unknown_agent_field="ignored")  # type: ignore[call-arg]
        assert inp.ticker_or_cik == "AAPL"


class TestSecFilingRecordAndSummary:
    def test_auto_uid_and_validation(self) -> None:
        fin = KeyFinancials(
            Revenues=XbrlMetric(
                concept="Revenues",
                annual=XbrlFact(value=391035000000, form="10-K", end_date="2024-09-28"),
            )
        )
        rec = SecFilingRecord(
            cik="0000320193",
            ticker="AAPL",
            company_name="Apple Inc.",
            form="8-K",
            form_items=["2.02", "9.01"],
            filing_date="2024-11-01",
            report_date="2024-09-28",
            accession_number="0000320193-24-000123",
            description="8-K — 2.02: Results of Operations and Financial Condition; 9.01: Financial Statements and Exhibits",
            document_url="https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm",
            key_financials=fin,
        )
        assert rec.uid == make_uid("0000320193", "0000320193-24-000123")
        assert len(rec.uid) == 16
        assert rec.form_items == ["2.02", "9.01"]
        assert rec.key_financials is not None
        assert rec.key_financials.Revenues is not None
        assert rec.key_financials.Revenues.annual is not None
        assert rec.key_financials.Revenues.annual.value == 391035000000

    def test_rejects_bad_cik_and_dates(self) -> None:
        with pytest.raises(ValidationError):
            SecFilingRecord(
                cik="320193",
                company_name="Apple Inc.",
                form="10-K",
                accession_number="0000320193-24-000123",
                document_url="https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl.htm",
            )
        with pytest.raises(ValidationError):
            SecFilingRecord(
                cik="0000320193",
                company_name="Apple Inc.",
                form="10-K",
                filing_date="11/01/2024",
                accession_number="0000320193-24-000123",
                document_url="https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl.htm",
            )

    def test_run_summary_serialization(self) -> None:
        summary = RunSummary(
            ticker_or_cik="AAPL",
            cik="0000320193",
            ticker="AAPL",
            company_name="Apple Inc.",
            records_returned=5,
            records_charged=5,
        )
        dumped = summary.model_dump()
        assert dumped["cik"] == "0000320193"
        assert dumped["records_charged"] == 5
        assert dumped["charge_limit_reached"] is False
