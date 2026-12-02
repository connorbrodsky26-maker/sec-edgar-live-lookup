"""SEC EDGAR ticker-to-CIK resolver and submissions filings parser."""

from __future__ import annotations

from dataclasses import dataclass
import os
from typing import Any, Optional, Sequence

import httpx
from rapidfuzz import process as rf_process

from src.cache import TTLCache, default_cache
from src.utils import (
    AsyncRateLimiter,
    build_sec_archive_url,
    is_cik_input,
    normalize_cik,
    parse_date_to_iso,
    request_with_retry,
)

DEFAULT_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
DEFAULT_SUBMISSIONS_BASE_URL = "https://data.sec.gov/submissions"

TICKERS_CACHE_KEY = "sec_company_tickers"
TICKERS_TTL_SECONDS = 86400.0  # 24 hours

SEC_8K_ITEM_DESCRIPTIONS: dict[str, str] = {
    "1.01": "Entry into a Material Definitive Agreement",
    "1.02": "Termination of a Material Definitive Agreement",
    "1.03": "Bankruptcy or Receivership",
    "1.04": "Mine Safety - Reporting of Shutdowns and Patterns of Violations",
    "1.05": "Material Cybersecurity Incidents",
    "2.01": "Completion of Acquisition or Disposition of Assets",
    "2.02": "Results of Operations and Financial Condition",
    "2.03": "Creation of a Direct Financial Obligation or an Off-Balance Sheet Arrangement",
    "2.04": "Triggering Events That Accelerate or Increase a Direct Financial Obligation",
    "2.05": "Costs Associated with Exit or Disposal Activities",
    "2.06": "Material Impairments",
    "3.01": "Notice of Delisting or Failure to Satisfy a Continued Listing Rule or Standard",
    "3.02": "Unregistered Sales of Equity Securities",
    "3.03": "Material Modification to Rights of Security Holders",
    "4.01": "Changes in Registrant's Certifying Accountant",
    "4.02": "Non-Reliance on Previously Issued Financial Statements",
    "5.01": "Changes in Control of Registrant",
    "5.02": "Departure/Election of Directors or Officers",
    "5.03": "Amendments to Articles of Incorporation or Bylaws",
    "5.04": "Temporary Suspension of Trading Under Registrant's Employee Benefit Plans",
    "5.05": "Amendment to the Registrant's Code of Ethics",
    "5.06": "Change in Shell Company Status",
    "5.07": "Submission of Matters to a Vote of Security Holders",
    "5.08": "Shareholder Director Nominations",
    "6.01": "ABS Informational and Computational Material",
    "6.02": "Change of Servicer or Trustee",
    "6.03": "Change in Credit Enhancement or Other External Support",
    "6.04": "Failure to Make a Required Distribution",
    "6.05": "Securities Act Updating Disclosure",
    "7.01": "Regulation FD Disclosure",
    "8.01": "Other Events",
    "9.01": "Financial Statements and Exhibits",
}


class SecEdgarError(Exception):
    """Base error raised for SEC EDGAR HTTP or payload failures."""

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.detail = message


class TickerNotFoundError(SecEdgarError):
    """Raised when a ticker symbol or CIK cannot be found in SEC EDGAR."""


@dataclass(frozen=True)
class ResolvedEntity:
    """Resolved SEC registrant identity (10-digit zero-padded CIK + optional ticker/name)."""

    cik: str
    ticker: Optional[str] = None
    company_name: Optional[str] = None
    cache_hit: bool = False


def get_tickers_url() -> str:
    """Return the SEC company_tickers.json endpoint URL (env-overridable for offline tests)."""
    return os.environ.get("SEC_EDGAR_TICKERS_URL", DEFAULT_TICKERS_URL).strip()


def get_submissions_base_url() -> str:
    """Return the SEC data.sec.gov/submissions base URL (env-overridable for offline tests)."""
    return os.environ.get("SEC_EDGAR_SUBMISSIONS_BASE_URL", DEFAULT_SUBMISSIONS_BASE_URL).strip()


def build_ticker_index(raw_payload: Any) -> dict[str, dict[str, str]]:
    """Convert SEC company_tickers.json payload into a compact uppercase ticker->entity dict."""
    entries: list[Any]
    if isinstance(raw_payload, dict):
        entries = list(raw_payload.values())
    elif isinstance(raw_payload, list):
        entries = raw_payload
    else:
        raise SecEdgarError("Unexpected SEC company_tickers.json payload structure.")

    index: dict[str, dict[str, str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_ticker = str(entry.get("ticker") or "").strip().upper()
        raw_cik = entry.get("cik_str")
        if not raw_ticker or raw_cik is None:
            continue
        try:
            cik10 = normalize_cik(raw_cik)
        except ValueError:
            continue
        title = str(entry.get("title") or "").strip()
        # Preserve first entry if duplicate ticker appears
        if raw_ticker not in index:
            index[raw_ticker] = {
                "cik": cik10,
                "ticker": raw_ticker,
                "title": title,
            }
    return index


async def load_ticker_index(
    client: httpx.AsyncClient,
    *,
    cache: TTLCache = default_cache,
    kv_store: Optional[Any] = None,
    rate_limiter: Optional[AsyncRateLimiter] = None,
    ttl_seconds: float = TICKERS_TTL_SECONDS,
) -> tuple[dict[str, dict[str, str]], bool]:
    """Load ticker-to-CIK mapping from 24-hour TTL cache or fetch from SEC EDGAR."""
    cached = await cache.get_with_kv_fallback(TICKERS_CACHE_KEY, kv_store=kv_store)
    if isinstance(cached, dict) and cached:
        return cached, True

    url = get_tickers_url()
    response = await request_with_retry(
        client,
        "GET",
        url,
        rate_limiter=rate_limiter,
    )
    if response.status_code >= 400:
        raise SecEdgarError(
            f"SEC company_tickers.json returned HTTP {response.status_code}.",
            status_code=response.status_code,
        )

    try:
        raw_payload = response.json()
    except ValueError as exc:
        raise SecEdgarError("SEC company_tickers.json returned invalid JSON.") from exc

    index = build_ticker_index(raw_payload)
    if not index:
        raise SecEdgarError("SEC company_tickers.json returned an empty ticker mapping.")

    await cache.set_with_kv_fallback(
        TICKERS_CACHE_KEY,
        index,
        ttl=ttl_seconds,
        kv_store=kv_store,
    )
    return index, False


def _lookup_ticker_in_index(
    ticker: str,
    index: dict[str, dict[str, str]],
) -> Optional[dict[str, str]]:
    """Look up ticker with exact match and '.' <-> '-' share-class normalization."""
    upper = ticker.strip().upper()
    if upper in index:
        return index[upper]

    if "." in upper:
        alt = upper.replace(".", "-")
        if alt in index:
            return index[alt]
    elif "-" in upper:
        alt = upper.replace("-", ".")
        if alt in index:
            return index[alt]

    return None


def _suggest_similar_tickers(ticker: str, index: dict[str, dict[str, str]]) -> list[str]:
    """Use rapidfuzz to suggest close ticker matches when an invalid ticker is provided."""
    if not index:
        return []
    matches = rf_process.extract(
        ticker.upper(),
        index.keys(),
        limit=3,
        score_cutoff=70,
    )
    return [str(match[0]) for match in matches]


async def resolve_ticker_or_cik(
    ticker_or_cik: str,
    client: httpx.AsyncClient,
    *,
    cache: TTLCache = default_cache,
    kv_store: Optional[Any] = None,
    rate_limiter: Optional[AsyncRateLimiter] = None,
) -> ResolvedEntity:
    """Resolve a stock ticker symbol or numeric SEC CIK into a 10-digit zero-padded CIK."""
    cleaned = ticker_or_cik.strip()
    if not cleaned:
        raise TickerNotFoundError("ticker_or_cik must be a non-empty ticker symbol or CIK.")

    # Direct CIK path: zero-pad immediately without needing a company_tickers.json network call
    if is_cik_input(cleaned):
        try:
            cik10 = normalize_cik(cleaned)
        except ValueError as exc:
            raise TickerNotFoundError(str(exc), status_code=400) from exc

        # Opportunistically enrich from local cache if already warm (zero network overhead)
        cached_index = cache.get(TICKERS_CACHE_KEY)
        if isinstance(cached_index, dict):
            for entry in cached_index.values():
                if isinstance(entry, dict) and entry.get("cik") == cik10:
                    return ResolvedEntity(
                        cik=cik10,
                        ticker=entry.get("ticker"),
                        company_name=entry.get("title") or None,
                        cache_hit=True,
                    )
        return ResolvedEntity(cik=cik10, ticker=None, company_name=None, cache_hit=False)

    # Stock ticker path: resolve via 24-hour TTL cached company_tickers.json
    index, cache_hit = await load_ticker_index(
        client,
        cache=cache,
        kv_store=kv_store,
        rate_limiter=rate_limiter,
    )
    matched = _lookup_ticker_in_index(cleaned, index)
    if matched is None:
        suggestions = _suggest_similar_tickers(cleaned, index)
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        raise TickerNotFoundError(
            f"Ticker '{cleaned.upper()}' was not found in SEC EDGAR company_tickers.json.{hint}",
            status_code=404,
        )

    return ResolvedEntity(
        cik=matched["cik"],
        ticker=matched["ticker"],
        company_name=matched.get("title") or None,
        cache_hit=cache_hit,
    )


async def fetch_company_submissions(
    cik10: str,
    client: httpx.AsyncClient,
    *,
    rate_limiter: Optional[AsyncRateLimiter] = None,
) -> dict[str, Any]:
    """Fetch `https://data.sec.gov/submissions/CIK{cik10}.json` for a 10-digit zero-padded CIK."""
    normalized = normalize_cik(cik10)
    url = f"{get_submissions_base_url().rstrip('/')}/CIK{normalized}.json"

    response = await request_with_retry(
        client,
        "GET",
        url,
        rate_limiter=rate_limiter,
    )
    if response.status_code == 404:
        raise TickerNotFoundError(
            f"SEC EDGAR submissions not found for CIK {normalized} (HTTP 404).",
            status_code=404,
        )
    if response.status_code >= 400:
        raise SecEdgarError(
            f"SEC EDGAR submissions returned HTTP {response.status_code} for CIK {normalized}.",
            status_code=response.status_code,
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise SecEdgarError(
            f"SEC EDGAR submissions for CIK {normalized} returned invalid JSON."
        ) from exc

    if not isinstance(payload, dict):
        raise SecEdgarError(f"Unexpected SEC submissions payload type for CIK {normalized}.")
    return payload


def _safe_col_value(column: Sequence[Any], idx: int) -> Optional[str]:
    if idx < len(column) and column[idx] is not None:
        text = str(column[idx]).strip()
        return text if text else None
    return None


def _parse_form_items(raw_items: Any) -> list[str]:
    """Normalize SEC `filings.recent.items` entry (list or comma-separated string) into item codes."""
    if raw_items is None:
        return []
    parts: list[Any]
    if isinstance(raw_items, (list, tuple)):
        parts = list(raw_items)
    elif isinstance(raw_items, str):
        parts = raw_items.split(",")
    else:
        return []

    seen: list[str] = []
    for item in parts:
        code = str(item or "").strip()
        if code and code not in seen:
            seen.append(code)
    return seen


def format_8k_item_descriptions(items: Sequence[str]) -> Optional[str]:
    """Format SEC Form 8-K item codes into concise human-readable event labels."""
    if not items:
        return None
    labels: list[str] = []
    for code in items:
        desc = SEC_8K_ITEM_DESCRIPTIONS.get(code)
        labels.append(f"{code}: {desc}" if desc else f"Item {code}")
    return "; ".join(labels)


def _enrich_description(
    form_upper: str,
    base_description: Optional[str],
    form_items: Sequence[str],
) -> Optional[str]:
    """Enrich Form 8-K / 8-K/A descriptions with concise SEC item event labels."""
    if form_upper not in {"8-K", "8-K/A"} or not form_items:
        return base_description

    items_summary = format_8k_item_descriptions(form_items)
    if not items_summary:
        return base_description

    generic_labels = {"", "8-K", "8-K/A", "FORM 8-K", "FORM 8-K/A"}
    normalized_base = (base_description or "").strip().upper()
    if normalized_base in generic_labels:
        return f"{form_upper} — {items_summary}"
    return f"{base_description} ({items_summary})"


def parse_recent_filings(
    submissions: dict[str, Any],
    *,
    cik10: str,
    ticker: Optional[str] = None,
    company_name: Optional[str] = None,
    form_types: Optional[Sequence[str]] = None,
    date_from: Optional[str] = None,
    limit: int = 10,
) -> tuple[list[dict[str, Any]], int, Optional[str], str]:
    """Parse columnar `filings.recent` arrays, construct archive URLs, and filter filings.

    Returns `(records, total_candidates, resolved_ticker, resolved_company_name)`.
    """
    normalized_cik = normalize_cik(cik10)

    # Resolve canonical ticker and entity name from submissions metadata when available
    sub_tickers = submissions.get("tickers")
    resolved_ticker = ticker
    if not resolved_ticker and isinstance(sub_tickers, list):
        for item in sub_tickers:
            candidate = str(item or "").strip().upper()
            if candidate:
                resolved_ticker = candidate
                break

    sub_name = str(submissions.get("name") or "").strip()
    resolved_company_name = sub_name or (company_name or "").strip() or "Unknown Registrant"

    filings_obj = submissions.get("filings")
    recent = filings_obj.get("recent") if isinstance(filings_obj, dict) else None
    if not isinstance(recent, dict):
        return [], 0, resolved_ticker, resolved_company_name

    accession_numbers = recent.get("accessionNumber") or []
    filing_dates = recent.get("filingDate") or []
    report_dates = recent.get("reportDate") or []
    forms = recent.get("form") or []
    primary_docs = recent.get("primaryDocument") or []
    primary_descs = recent.get("primaryDocDescription") or []
    items_column = recent.get("items") or []

    allowed_forms = (
        {str(f).strip().upper() for f in form_types if str(f).strip()}
        if form_types
        else set()
    )

    matched: list[dict[str, Any]] = []
    seen_accessions: set[str] = set()

    for idx in range(len(accession_numbers)):
        accession = _safe_col_value(accession_numbers, idx)
        form = _safe_col_value(forms, idx)
        if not accession or not form:
            continue

        form_upper = form.upper()
        if allowed_forms and form_upper not in allowed_forms:
            continue

        filing_date = parse_date_to_iso(_safe_col_value(filing_dates, idx))
        if date_from:
            if not filing_date or filing_date < date_from:
                continue

        if accession in seen_accessions:
            continue
        seen_accessions.add(accession)

        report_date = parse_date_to_iso(_safe_col_value(report_dates, idx))
        primary_doc = _safe_col_value(primary_docs, idx)
        raw_items = items_column[idx] if idx < len(items_column) else None
        form_items = _parse_form_items(raw_items)
        base_description = _safe_col_value(primary_descs, idx)
        description = _enrich_description(form_upper, base_description, form_items)
        document_url = build_sec_archive_url(normalized_cik, accession, primary_doc)

        matched.append(
            {
                "cik": normalized_cik,
                "ticker": resolved_ticker,
                "company_name": resolved_company_name,
                "form": form_upper,
                "form_items": form_items,
                "filing_date": filing_date,
                "report_date": report_date,
                "accession_number": accession,
                "description": description,
                "document_url": document_url,
            }
        )

    # Sort newest filing_date first (Python sort is stable, preserving SEC order on ties)
    matched.sort(key=lambda item: item["filing_date"] or "", reverse=True)
    total_candidates = len(matched)
    return matched[:limit], total_candidates, resolved_ticker, resolved_company_name
