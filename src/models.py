"""Strict Pydantic v2 data models and validators for sec-edgar-live-lookup."""

from __future__ import annotations

from datetime import datetime
import hashlib
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DiagnosticStatus = Literal["ok", "empty", "degraded", "error"]

DEFAULT_FORM_TYPES: list[str] = ["10-K", "10-Q", "8-K"]
ISO_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CIK10_PATTERN = re.compile(r"^\d{10}$")


def make_uid(cik: str, accession_number: str) -> str:
    """Return a deterministic 16-character SHA-256 hex digest for deduplication."""
    raw = f"{cik.strip()}:{accession_number.strip().upper()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _clean_optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    text = str(value).strip()
    return text if text else None


class ActorInput(BaseModel):
    """Validated flat input schema for the sec-edgar-live-lookup Apify Actor."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    ticker_or_cik: str = Field(
        min_length=1,
        description="Stock ticker symbol (e.g., 'AAPL', 'NVDA') or 10-digit SEC CIK.",
    )
    form_types: list[str] = Field(
        default_factory=lambda: list(DEFAULT_FORM_TYPES),
        description=(
            "SEC form types to filter (default ['10-K', '10-Q', '8-K']; "
            "add '4' explicitly when insider trading disclosures are desired)."
        ),
    )
    include_financials: bool = Field(
        default=True,
        description="Fetch latest US-GAAP XBRL metrics concurrently.",
    )
    attach_financials_to_all_rows: bool = Field(
        default=False,
        description=(
            "If False (default, MCP token-optimized), attach key_financials only to the first "
            "dataset record while always storing the full snapshot in KV Store OUTPUT. "
            "Set True to repeat key_financials on every dataset row."
        ),
    )
    date_from: Optional[str] = Field(
        default=None,
        description="Optional ISO-8601 date filter (YYYY-MM-DD). Filings on or after this date.",
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=50,
        description="Maximum filing records to return and bill via Pay-Per-Event.",
    )

    @field_validator("ticker_or_cik", mode="before")
    @classmethod
    def _validate_ticker_or_cik(cls, value: Any) -> str:
        cleaned = _clean_optional_str(value)
        if not cleaned:
            raise ValueError("ticker_or_cik is required and must be a non-empty ticker or CIK.")
        return cleaned.upper()

    @field_validator("form_types", mode="before")
    @classmethod
    def _normalize_form_types(cls, value: Any) -> list[str]:
        if value is None:
            return list(DEFAULT_FORM_TYPES)
        if isinstance(value, str):
            parts = [p.strip().upper() for p in value.split(",") if p.strip()]
            return list(dict.fromkeys(parts))
        if not isinstance(value, list):
            raise ValueError("form_types must be a list of SEC form type strings.")
        seen: list[str] = []
        for item in value:
            norm = str(item or "").strip().upper()
            if norm and norm not in seen:
                seen.append(norm)
        return seen

    @field_validator("date_from", mode="before")
    @classmethod
    def _normalize_date_from(cls, value: Any) -> Optional[str]:
        return _clean_optional_str(value)

    @field_validator("date_from")
    @classmethod
    def _validate_date_from(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not ISO_DATE_PATTERN.match(value):
            raise ValueError("date_from must be in ISO format YYYY-MM-DD.")
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"date_from is not a valid calendar date: {value}") from exc
        return value


class XbrlFact(BaseModel):
    """Single reported US-GAAP XBRL fact (annual 10-K or quarterly 10-Q)."""

    model_config = ConfigDict(str_strip_whitespace=True)

    value: int | float
    unit: str = Field(default="USD")
    form: str = Field(min_length=1)
    filed: Optional[str] = None
    end_date: Optional[str] = None
    start_date: Optional[str] = None
    fiscal_year: Optional[int] = None
    fiscal_period: Optional[str] = None
    accession_number: Optional[str] = None


class XbrlMetric(BaseModel):
    """Most recent annual (10-K) and quarterly (10-Q) values for one US-GAAP XBRL concept."""

    model_config = ConfigDict(str_strip_whitespace=True)

    concept: str = Field(min_length=1)
    annual: Optional[XbrlFact] = None
    quarterly: Optional[XbrlFact] = None


class KeyFinancials(BaseModel):
    """Compact US-GAAP XBRL financials snapshot returned in dataset records and OUTPUT."""

    model_config = ConfigDict(str_strip_whitespace=True)

    Revenues: Optional[XbrlMetric] = None
    NetIncomeLoss: Optional[XbrlMetric] = None
    Assets: Optional[XbrlMetric] = None
    CashAndCashEquivalentsAtCarryingValue: Optional[XbrlMetric] = None


class SecFilingRecord(BaseModel):
    """Normalized SEC EDGAR filing record pushed to the Apify dataset and billed via PPE."""

    model_config = ConfigDict(str_strip_whitespace=True)

    uid: str = Field(
        default="",
        description="Deterministic SHA-256 short hash of `{cik}:{accession_number}`.",
    )
    cik: str = Field(description="10-digit zero-padded SEC CIK.")
    ticker: Optional[str] = Field(default=None)
    company_name: str = Field(min_length=1)
    form: str = Field(min_length=1)
    form_items: list[str] = Field(
        default_factory=list,
        description="SEC event item codes reported on Form 8-K filings (e.g., ['2.02', '9.01']).",
    )
    filing_date: Optional[str] = Field(default=None)
    report_date: Optional[str] = Field(default=None)
    accession_number: str = Field(min_length=1)
    description: Optional[str] = Field(default=None)
    document_url: str = Field(min_length=1)
    key_financials: Optional[KeyFinancials] = Field(default=None)

    @field_validator("cik")
    @classmethod
    def _validate_cik10(cls, value: str) -> str:
        if not CIK10_PATTERN.match(value):
            raise ValueError(f"cik must be a 10-digit zero-padded string, got: {value!r}")
        return value

    @field_validator("filing_date", "report_date")
    @classmethod
    def _validate_optional_iso_date(cls, value: Optional[str]) -> Optional[str]:
        if value is None or value == "":
            return None
        if not ISO_DATE_PATTERN.match(value):
            raise ValueError(f"Date must be YYYY-MM-DD, got: {value!r}")
        datetime.strptime(value, "%Y-%m-%d")
        return value

    @model_validator(mode="after")
    def _ensure_uid(self) -> SecFilingRecord:
        if not self.uid:
            self.uid = make_uid(self.cik, self.accession_number)
        return self


class SourceDiagnostic(BaseModel):
    """Per-endpoint SEC EDGAR execution telemetry and degradation diagnostics."""

    endpoint: str
    status: DiagnosticStatus
    latency_ms: float = Field(default=0.0, ge=0.0)
    records_fetched: int = Field(default=0, ge=0)
    error_detail: Optional[str] = None


class RunSummary(BaseModel):
    """Compact summary and XBRL snapshot written to Key-Value Store under key 'OUTPUT'."""

    ticker_or_cik: Optional[str] = None
    cik: Optional[str] = None
    ticker: Optional[str] = None
    company_name: Optional[str] = None
    form_types: list[str] = Field(default_factory=list)
    date_from: Optional[str] = None
    include_financials: bool = True
    total_candidates: int = 0
    records_returned: int = 0
    records_charged: int = 0
    charge_limit_reached: bool = False
    total_latency_ms: float = 0.0
    key_financials: Optional[KeyFinancials] = None
    warnings: list[str] = Field(default_factory=list)
    diagnostics: list[SourceDiagnostic] = Field(default_factory=list)
