"""Apify Actor orchestrator and Pay-Per-Event (PPE) engine for sec-edgar-live-lookup."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any, Optional

from apify import Actor
import httpx
from pydantic import ValidationError

# Support direct invocation (`python src/main.py`) in addition to `python -m src`
if __package__ in (None, ""):
    _PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
    if _PROJECT_ROOT not in sys.path:
        sys.path.insert(0, _PROJECT_ROOT)

from src.cache import TTLCache, default_cache
from src.models import (
    ActorInput,
    KeyFinancials,
    RunSummary,
    SecFilingRecord,
    SourceDiagnostic,
)
from src.sec_client import (
    SecEdgarError,
    TickerNotFoundError,
    fetch_company_submissions,
    parse_recent_filings,
    resolve_ticker_or_cik,
)
from src.utils import AsyncRateLimiter, create_http_client
from src.xbrl import fetch_key_financials

logger = logging.getLogger(__name__)

PPE_EVENT_NAME = "sec-record"
DEFAULT_ENDPOINT_BUDGET_SECONDS = 3.2


@dataclass
class LookupResult:
    """Result container returned by `execute_sec_lookup`."""

    records: list[SecFilingRecord]
    key_financials: Optional[KeyFinancials]
    cik: str
    ticker: Optional[str]
    company_name: str
    total_candidates: int
    diagnostics: list[SourceDiagnostic]


async def _fetch_submissions_with_diag(
    cik10: str,
    client: httpx.AsyncClient,
    *,
    rate_limiter: AsyncRateLimiter,
    timeout_seconds: float,
) -> tuple[dict[str, Any], SourceDiagnostic]:
    started = time.perf_counter()
    try:
        payload = await asyncio.wait_for(
            fetch_company_submissions(cik10, client, rate_limiter=rate_limiter),
            timeout=timeout_seconds,
        )
    except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
        raise SecEdgarError(
            f"SEC EDGAR submissions timed out after {timeout_seconds:.1f}s for CIK {cik10}.",
            status_code=504,
        ) from exc

    latency_ms = round((time.perf_counter() - started) * 1000, 2)
    recent = payload.get("filings", {}).get("recent", {}) if isinstance(payload, dict) else {}
    raw_count = len(recent.get("accessionNumber") or []) if isinstance(recent, dict) else 0
    return payload, SourceDiagnostic(
        endpoint="SEC:submissions",
        status="ok" if raw_count > 0 else "empty",
        latency_ms=latency_ms,
        records_fetched=raw_count,
        error_detail=None,
    )


async def execute_sec_lookup(
    actor_input: ActorInput,
    *,
    client: Optional[httpx.AsyncClient] = None,
    kv_store: Optional[Any] = None,
    cache: TTLCache = default_cache,
    rate_limiter: Optional[AsyncRateLimiter] = None,
    timeout_seconds: float = DEFAULT_ENDPOINT_BUDGET_SECONDS,
) -> LookupResult:
    """Resolve ticker/CIK, then fetch SEC submissions and XBRL concepts concurrently."""
    limiter = rate_limiter or AsyncRateLimiter()
    owns_client = client is None
    http_client = client or create_http_client(timeout=min(3.5, timeout_seconds))
    diagnostics: list[SourceDiagnostic] = []

    try:
        # Step 1: Resolve ticker or CIK to 10-digit zero-padded CIK
        resolve_started = time.perf_counter()
        try:
            entity = await asyncio.wait_for(
                resolve_ticker_or_cik(
                    actor_input.ticker_or_cik,
                    http_client,
                    cache=cache,
                    kv_store=kv_store,
                    rate_limiter=limiter,
                ),
                timeout=timeout_seconds,
            )
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise SecEdgarError(
                f"SEC EDGAR ticker resolution timed out after {timeout_seconds:.1f}s.",
                status_code=504,
            ) from exc
        resolve_ms = round((time.perf_counter() - resolve_started) * 1000, 2)
        diagnostics.append(
            SourceDiagnostic(
                endpoint="SEC:ticker_resolver",
                status="ok",
                latency_ms=resolve_ms,
                records_fetched=1,
                error_detail=None,
            )
        )

        # Step 2: Fetch submissions and (optionally) 4 XBRL concepts concurrently
        submissions_coro = _fetch_submissions_with_diag(
            entity.cik,
            http_client,
            rate_limiter=limiter,
            timeout_seconds=timeout_seconds,
        )

        key_financials: Optional[KeyFinancials] = None
        if actor_input.include_financials:
            xbrl_coro = fetch_key_financials(
                entity.cik,
                http_client,
                rate_limiter=limiter,
                timeout_seconds=timeout_seconds,
            )
            (submissions_payload, sub_diag), (raw_financials, xbrl_diags) = await asyncio.gather(
                submissions_coro,
                xbrl_coro,
            )
            diagnostics.append(sub_diag)
            diagnostics.extend(SourceDiagnostic.model_validate(d) for d in xbrl_diags)
            key_financials = KeyFinancials.model_validate(raw_financials)
        else:
            submissions_payload, sub_diag = await submissions_coro
            diagnostics.append(sub_diag)
    finally:
        if owns_client:
            await http_client.aclose()

    parsed_rows, total_candidates, resolved_ticker, resolved_company_name = parse_recent_filings(
        submissions_payload,
        cik10=entity.cik,
        ticker=entity.ticker,
        company_name=entity.company_name,
        form_types=actor_input.form_types,
        date_from=actor_input.date_from,
        limit=actor_input.limit,
    )

    records = [
        SecFilingRecord(
            **row,
            key_financials=(
                key_financials
                if (actor_input.attach_financials_to_all_rows or idx == 0)
                else None
            ),
        )
        for idx, row in enumerate(parsed_rows)
    ]

    return LookupResult(
        records=records,
        key_financials=key_financials,
        cik=entity.cik,
        ticker=resolved_ticker,
        company_name=resolved_company_name,
        total_candidates=total_candidates,
        diagnostics=diagnostics,
    )


def _parse_max_paid_dataset_items() -> Optional[int]:
    raw = os.environ.get("ACTOR_MAX_PAID_DATASET_ITEMS")
    if raw is None or not str(raw).strip():
        return None
    try:
        parsed = int(str(raw).strip())
        return max(0, parsed)
    except ValueError:
        return None


async def main() -> None:
    """Apify Actor main entry point."""
    started = time.perf_counter()

    async with Actor:
        raw_input = await Actor.get_input() or {}

        try:
            actor_input = ActorInput.model_validate(raw_input)
        except ValidationError as exc:
            message = f"Invalid Actor input: {exc.errors()[0].get('msg', str(exc))}"
            Actor.log.error(message)
            await Actor.fail(status_message=message)
            return

        kv_store = await Actor.open_key_value_store()

        try:
            lookup = await execute_sec_lookup(actor_input, kv_store=kv_store)
        except (TickerNotFoundError, SecEdgarError) as exc:
            total_latency_ms = round((time.perf_counter() - started) * 1000, 2)
            error_diag = SourceDiagnostic(
                endpoint="SEC:lookup",
                status="error",
                latency_ms=total_latency_ms,
                records_fetched=0,
                error_detail=exc.detail,
            )
            summary = RunSummary(
                ticker_or_cik=actor_input.ticker_or_cik,
                form_types=actor_input.form_types,
                date_from=actor_input.date_from,
                include_financials=actor_input.include_financials,
                total_candidates=0,
                records_returned=0,
                records_charged=0,
                charge_limit_reached=False,
                total_latency_ms=total_latency_ms,
                key_financials=None,
                warnings=[exc.detail],
                diagnostics=[error_diag],
            )
            await Actor.set_value("OUTPUT", summary.model_dump())
            Actor.log.error(exc.detail)
            await Actor.fail(status_message=exc.detail)
            return

        warnings: list[str] = [
            f"{d.endpoint} ({d.status}): {d.error_detail}"
            for d in lookup.diagnostics
            if d.status in {"degraded", "error"} and d.error_detail
        ]

        charging_manager = Actor.get_charging_manager()
        is_ppe = charging_manager.get_pricing_info().is_pay_per_event
        max_paid_items = _parse_max_paid_dataset_items()

        records_returned = 0
        records_charged = 0
        charge_limit_reached = False

        for record in lookup.records:
            if max_paid_items is not None and records_returned >= max_paid_items:
                charge_limit_reached = True
                Actor.log.info(
                    "Reached ACTOR_MAX_PAID_DATASET_ITEMS cap (%d); halting dataset push.",
                    max_paid_items,
                )
                break

            charge_result = await Actor.push_data(
                record.model_dump(),
                charged_event_name=PPE_EVENT_NAME,
            )

            if is_ppe:
                if charge_result.charged_count > 0:
                    records_returned += charge_result.charged_count
                    records_charged += charge_result.charged_count
                if charge_result.event_charge_limit_reached:
                    charge_limit_reached = True
                    Actor.log.info(
                        "Pay-Per-Event charge limit reached after %d charged records; halting.",
                        records_charged,
                    )
                    break
            else:
                records_returned += 1

            if max_paid_items is not None and records_returned >= max_paid_items:
                charge_limit_reached = True
                break

        total_latency_ms = round((time.perf_counter() - started) * 1000, 2)
        summary = RunSummary(
            ticker_or_cik=actor_input.ticker_or_cik,
            cik=lookup.cik,
            ticker=lookup.ticker,
            company_name=lookup.company_name,
            form_types=actor_input.form_types,
            date_from=actor_input.date_from,
            include_financials=actor_input.include_financials,
            total_candidates=lookup.total_candidates,
            records_returned=records_returned,
            records_charged=records_charged,
            charge_limit_reached=charge_limit_reached,
            total_latency_ms=total_latency_ms,
            key_financials=lookup.key_financials,
            warnings=warnings,
            diagnostics=lookup.diagnostics,
        )
        await Actor.set_value("OUTPUT", summary.model_dump())

        Actor.log.info(
            "sec-edgar-live-lookup complete: cik=%s ticker=%s returned=%d charged=%d candidates=%d latency_ms=%.1f",
            lookup.cik,
            lookup.ticker,
            records_returned,
            records_charged,
            lookup.total_candidates,
            total_latency_ms,
        )


if __name__ == "__main__":
    asyncio.run(main())
