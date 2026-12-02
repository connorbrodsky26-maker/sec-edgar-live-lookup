"""Compact concurrent US-GAAP XBRL financial extractor using SEC companyconcept endpoints."""

from __future__ import annotations

import asyncio
from datetime import datetime
import os
import time
from typing import Any, Optional, Sequence

import httpx

from src.utils import AsyncRateLimiter, normalize_cik, parse_date_to_iso, request_with_retry

DEFAULT_XBRL_BASE_URL = "https://data.sec.gov/api/xbrl/companyconcept"

XBRL_CONCEPTS: tuple[str, ...] = (
    "Revenues",
    "NetIncomeLoss",
    "Assets",
    "CashAndCashEquivalentsAtCarryingValue",
)

# Ordered fallback tags when us-gaap:Revenues returns 404 or stale pre-ASC-606 data
# (covers ASC 606 filers, legacy filers, banks, and financial institutions).
REVENUE_FALLBACK_CONCEPTS: tuple[str, ...] = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
    "InterestAndDividendIncomeOperating",
    "RevenuesNetOfInterestExpense",
)
# Backward-compatible alias for primary ASC 606 fallback
REVENUE_FALLBACK_CONCEPT = REVENUE_FALLBACK_CONCEPTS[0]

ANNUAL_FORMS = frozenset({"10-K", "10-K/A"})
QUARTERLY_FORMS = frozenset({"10-Q", "10-Q/A"})


def get_xbrl_base_url() -> str:
    """Return the SEC companyconcept base URL (env-overridable for offline tests)."""
    return os.environ.get("SEC_EDGAR_XBRL_BASE_URL", DEFAULT_XBRL_BASE_URL).strip()


def _parse_iso_dt(date_str: Optional[str]) -> Optional[datetime]:
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        return None


def _period_duration_days(start_iso: Optional[str], end_iso: Optional[str]) -> Optional[int]:
    start_dt = _parse_iso_dt(start_iso)
    end_dt = _parse_iso_dt(end_iso)
    if start_dt is None or end_dt is None:
        return None
    return (end_dt - start_dt).days


def _select_unit_facts(payload: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Select the preferred currency unit list (USD first, then any available unit)."""
    units = payload.get("units")
    if not isinstance(units, dict) or not units:
        return "USD", []

    if isinstance(units.get("USD"), list):
        return "USD", [f for f in units["USD"] if isinstance(f, dict)]

    for unit_name, fact_list in units.items():
        if isinstance(fact_list, list):
            return str(unit_name), [f for f in fact_list if isinstance(f, dict)]

    return "USD", []


def _normalize_fact(raw: dict[str, Any], unit: str) -> Optional[dict[str, Any]]:
    """Normalize a single SEC XBRL fact object into a compact, serializable dictionary."""
    val = raw.get("val")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None

    form = str(raw.get("form") or "").strip().upper()
    if not form:
        return None

    end_iso = parse_date_to_iso(raw.get("end"))
    start_iso = parse_date_to_iso(raw.get("start"))
    filed_iso = parse_date_to_iso(raw.get("filed"))

    fy_raw = raw.get("fy")
    fiscal_year: Optional[int] = None
    if isinstance(fy_raw, int) and not isinstance(fy_raw, bool):
        fiscal_year = fy_raw
    elif isinstance(fy_raw, str) and fy_raw.strip().isdigit():
        fiscal_year = int(fy_raw.strip())

    fp_raw = raw.get("fp")
    fiscal_period = str(fp_raw).strip().upper() if fp_raw is not None and str(fp_raw).strip() else None

    accn_raw = raw.get("accn")
    accession_number = (
        str(accn_raw).strip() if accn_raw is not None and str(accn_raw).strip() else None
    )

    return {
        "value": val,
        "unit": unit,
        "form": form,
        "filed": filed_iso,
        "end_date": end_iso,
        "start_date": start_iso,
        "fiscal_year": fiscal_year,
        "fiscal_period": fiscal_period,
        "accession_number": accession_number,
    }


def _pick_latest_fact(
    facts: list[dict[str, Any]],
    *,
    allowed_forms: frozenset[str],
    period_kind: str,
) -> Optional[dict[str, Any]]:
    """Select the latest annual (10-K) or single-quarter (10-Q) fact from normalized XBRL entries."""
    candidates = [f for f in facts if f["form"] in allowed_forms]
    if not candidates:
        return None

    has_durations = any(
        _period_duration_days(f["start_date"], f["end_date"]) is not None for f in candidates
    )

    if has_durations:
        if period_kind == "annual":
            full_year = [
                f
                for f in candidates
                if (
                    (_period_duration_days(f["start_date"], f["end_date"]) or 0) >= 300
                    or f["fiscal_period"] == "FY"
                )
            ]
            if full_year:
                candidates = full_year
        elif period_kind == "quarterly":
            single_quarter = [
                f
                for f in candidates
                if 60 <= (_period_duration_days(f["start_date"], f["end_date"]) or 0) <= 120
            ]
            if single_quarter:
                candidates = single_quarter

    candidates.sort(
        key=lambda f: (
            f["end_date"] or "",
            f["filed"] or "",
            f["accession_number"] or "",
        ),
        reverse=True,
    )
    return candidates[0]


def parse_company_concept(concept: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Extract the most recent annual (10-K) and quarterly (10-Q) facts from a companyconcept JSON."""
    unit, raw_facts = _select_unit_facts(payload)
    normalized = [
        fact
        for raw in raw_facts
        if (fact := _normalize_fact(raw, unit)) is not None
    ]

    annual = _pick_latest_fact(normalized, allowed_forms=ANNUAL_FORMS, period_kind="annual")
    quarterly = _pick_latest_fact(
        normalized, allowed_forms=QUARTERLY_FORMS, period_kind="quarterly"
    )

    tag_name = str(payload.get("tag") or concept).strip() or concept
    return {
        "concept": tag_name,
        "annual": annual,
        "quarterly": quarterly,
    }


async def fetch_single_concept(
    cik10: str,
    concept: str,
    client: httpx.AsyncClient,
    *,
    rate_limiter: Optional[AsyncRateLimiter] = None,
    timeout_seconds: float = 3.2,
    allow_revenue_fallback: bool = True,
) -> tuple[Optional[dict[str, Any]], dict[str, Any]]:
    """Fetch and parse a single US-GAAP XBRL concept JSON for a company."""
    normalized_cik = normalize_cik(cik10)
    base_url = get_xbrl_base_url().rstrip("/")
    url = f"{base_url}/CIK{normalized_cik}/us-gaap/{concept}.json"
    endpoint_label = f"XBRL:{concept}"
    started = time.perf_counter()

    try:
        response = await asyncio.wait_for(
            request_with_retry(client, "GET", url, rate_limiter=rate_limiter),
            timeout=timeout_seconds,
        )
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return None, {
            "endpoint": endpoint_label,
            "status": "degraded",
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "records_fetched": 0,
            "error_detail": f"XBRL concept {concept} timed out after {timeout_seconds:.1f}s.",
        }
    except Exception as exc:  # noqa: BLE001
        return None, {
            "endpoint": endpoint_label,
            "status": "error",
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "records_fetched": 0,
            "error_detail": f"XBRL concept {concept} request failed: {exc}",
        }

    # If primary us-gaap:Revenues returns 404, walk ordered fallback tags (ASC 606, legacy, banks)
    if response.status_code == 404 and concept == "Revenues" and allow_revenue_fallback:
        for fallback_concept in REVENUE_FALLBACK_CONCEPTS:
            remaining = timeout_seconds - (time.perf_counter() - started)
            if remaining <= 0.25:
                break
            fallback_url = f"{base_url}/CIK{normalized_cik}/us-gaap/{fallback_concept}.json"
            try:
                fallback_resp = await asyncio.wait_for(
                    request_with_retry(client, "GET", fallback_url, rate_limiter=rate_limiter),
                    timeout=remaining,
                )
            except Exception:  # noqa: BLE001
                continue

            if fallback_resp.status_code == 200:
                try:
                    fb_payload = fallback_resp.json()
                except ValueError:
                    continue
                if isinstance(fb_payload, dict):
                    fb_parsed = parse_company_concept(fallback_concept, fb_payload)
                    if fb_parsed["annual"] is not None or fb_parsed["quarterly"] is not None:
                        response = fallback_resp
                        break

    latency_ms = round((time.perf_counter() - started) * 1000, 2)

    if response.status_code == 404:
        return None, {
            "endpoint": endpoint_label,
            "status": "empty",
            "latency_ms": latency_ms,
            "records_fetched": 0,
            "error_detail": None,
        }

    if response.status_code >= 400:
        return None, {
            "endpoint": endpoint_label,
            "status": "degraded" if response.status_code in {403, 429} else "error",
            "latency_ms": latency_ms,
            "records_fetched": 0,
            "error_detail": f"XBRL concept {concept} returned HTTP {response.status_code}.",
        }

    try:
        payload = response.json()
    except ValueError:
        return None, {
            "endpoint": endpoint_label,
            "status": "error",
            "latency_ms": latency_ms,
            "records_fetched": 0,
            "error_detail": f"XBRL concept {concept} returned invalid JSON.",
        }

    if not isinstance(payload, dict):
        return None, {
            "endpoint": endpoint_label,
            "status": "error",
            "latency_ms": latency_ms,
            "records_fetched": 0,
            "error_detail": f"XBRL concept {concept} returned unexpected JSON type.",
        }

    parsed = parse_company_concept(concept, payload)
    fact_count = int(parsed["annual"] is not None) + int(parsed["quarterly"] is not None)
    return parsed if fact_count > 0 else None, {
        "endpoint": endpoint_label,
        "status": "ok" if fact_count > 0 else "empty",
        "latency_ms": latency_ms,
        "records_fetched": fact_count,
        "error_detail": None,
    }


def _latest_metric_end_date(metric: Optional[dict[str, Any]]) -> str:
    """Return the newest ISO end_date across annual/quarterly facts of a metric."""
    if not isinstance(metric, dict):
        return ""
    dates = [
        fact.get("end_date") or ""
        for fact in (metric.get("annual"), metric.get("quarterly"))
        if isinstance(fact, dict)
    ]
    return max(dates, default="")


async def fetch_key_financials(
    cik10: str,
    client: httpx.AsyncClient,
    *,
    concepts: Sequence[str] = XBRL_CONCEPTS,
    rate_limiter: Optional[AsyncRateLimiter] = None,
    timeout_seconds: float = 3.2,
) -> tuple[dict[str, Optional[dict[str, Any]]], list[dict[str, Any]]]:
    """Fetch all compact US-GAAP XBRL financial concepts concurrently."""
    normalized_cik = normalize_cik(cik10)
    results = await asyncio.gather(
        *[
            fetch_single_concept(
                normalized_cik,
                concept,
                client,
                rate_limiter=rate_limiter,
                timeout_seconds=timeout_seconds,
            )
            for concept in concepts
        ],
        return_exceptions=True,
    )

    financials: dict[str, Optional[dict[str, Any]]] = {}
    diagnostics: list[dict[str, Any]] = []

    for concept, result in zip(concepts, results):
        if isinstance(result, BaseException):
            financials[concept] = None
            diagnostics.append(
                {
                    "endpoint": f"XBRL:{concept}",
                    "status": "error",
                    "latency_ms": 0.0,
                    "records_fetched": 0,
                    "error_detail": str(result),
                }
            )
            continue

        metric, diag = result
        financials[concept] = metric
        diagnostics.append(diag)

    # If us-gaap:Revenues returned stale data compared to sibling concepts
    # (e.g., Apple stopped reporting us-gaap:Revenues after FY2018, or banks use
    # InterestAndDividendIncomeOperating / RevenuesNetOfInterestExpense),
    # walk the ordered fallback list to find current revenue figures.
    if "Revenues" in financials:
        rev_metric = financials["Revenues"]
        rev_end = _latest_metric_end_date(rev_metric)
        peer_ends = [
            _latest_metric_end_date(val)
            for key, val in financials.items()
            if key != "Revenues" and val is not None
        ]
        newest_peer_end = max(peer_ends, default="")
        rev_dt = _parse_iso_dt(rev_end)
        peer_dt = _parse_iso_dt(newest_peer_end)
        is_stale_revenues = (
            rev_metric is not None
            and rev_dt is not None
            and peer_dt is not None
            and (peer_dt - rev_dt).days > 180
        )
        if is_stale_revenues:
            current_concept = rev_metric.get("concept")
            best_metric: Optional[dict[str, Any]] = None
            best_diag: Optional[dict[str, Any]] = None
            best_end = rev_end
            fallback_started = time.perf_counter()

            for fallback_concept in REVENUE_FALLBACK_CONCEPTS:
                if fallback_concept == current_concept:
                    continue
                remaining = timeout_seconds - (time.perf_counter() - fallback_started)
                if remaining <= 0.25:
                    break
                fb_metric, fb_diag = await fetch_single_concept(
                    normalized_cik,
                    fallback_concept,
                    client,
                    rate_limiter=rate_limiter,
                    timeout_seconds=remaining,
                    allow_revenue_fallback=False,
                )
                if fb_metric is None:
                    continue
                fb_end = _latest_metric_end_date(fb_metric)
                if fb_end > best_end:
                    best_metric = fb_metric
                    best_diag = fb_diag
                    best_end = fb_end
                    fb_dt = _parse_iso_dt(fb_end)
                    if fb_dt is not None and peer_dt is not None and (peer_dt - fb_dt).days <= 180:
                        break

            if best_metric is not None and best_diag is not None:
                financials["Revenues"] = best_metric
                diagnostics.append(best_diag)

    return financials, diagnostics
