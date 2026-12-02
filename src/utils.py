"""Shared SEC EDGAR HTTP client factory, <8 req/s rate limiter, retries, and utilities."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
import os
import re
import time
from typing import Any, Mapping, Optional

import httpx

DEFAULT_SEC_USER_AGENT = "SECEdgarLiveLookup/1.0 connorbrodsky26@gmail.com"
SEC_USER_AGENT = DEFAULT_SEC_USER_AGENT
SEC_HEADERS: dict[str, str] = {
    "User-Agent": SEC_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Encoding": "gzip, deflate",
}


def get_sec_user_agent() -> str:
    """Return the declared SEC EDGAR User-Agent, allowing override via SEC_EDGAR_USER_AGENT."""
    override = os.environ.get("SEC_EDGAR_USER_AGENT", "").strip()
    return override if override else DEFAULT_SEC_USER_AGENT


def get_sec_headers() -> dict[str, str]:
    """Return fresh SEC-compliant HTTP headers with the active User-Agent."""
    return {
        "User-Agent": get_sec_user_agent(),
        "Accept": "application/json, text/plain, */*",
        "Accept-Encoding": "gzip, deflate",
    }

DEFAULT_TIMEOUT_SECONDS = 3.5
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})
MAX_RETRIES = 2
DEFAULT_MAX_REQUESTS_PER_SECOND = 7  # Strictly under SEC's 8 req/s guardrail

_CIK_INPUT_RE = re.compile(r"^(?:CIK)?\s*(\d{1,10})$", re.IGNORECASE)
_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")
_COMPACT_DATE_RE = re.compile(r"^\d{8}$")


class AsyncRateLimiter:
    """Sliding-window async rate limiter keeping request rate strictly under max_requests/period."""

    def __init__(
        self,
        max_requests: int = DEFAULT_MAX_REQUESTS_PER_SECOND,
        period_seconds: float = 1.0,
    ) -> None:
        if max_requests < 1:
            raise ValueError("max_requests must be >= 1")
        if period_seconds <= 0:
            raise ValueError("period_seconds must be > 0")
        self.max_requests = max_requests
        self.period_seconds = float(period_seconds)
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        """Wait until a request slot is available within the rolling time window."""
        while True:
            async with self._lock:
                now = time.monotonic()
                cutoff = now - self.period_seconds
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()

                if len(self._timestamps) < self.max_requests:
                    self._timestamps.append(now)
                    return

                wait_seconds = (self._timestamps[0] + self.period_seconds) - now

            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)


def create_http_client(
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    headers: Optional[Mapping[str, str]] = None,
) -> httpx.AsyncClient:
    """Create a shared async HTTP client with SEC-compliant User-Agent and strict timeout."""
    merged_headers = get_sec_headers()
    if headers:
        merged_headers.update(headers)
    # Guarantee SEC EDGAR User-Agent is never cleared or blank
    if not str(merged_headers.get("User-Agent") or "").strip():
        merged_headers["User-Agent"] = get_sec_user_agent()

    return httpx.AsyncClient(
        headers=merged_headers,
        timeout=httpx.Timeout(timeout, connect=min(2.0, timeout)),
        follow_redirects=True,
        http2=False,
        limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
        transport=transport,
    )


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    params: Optional[Mapping[str, Any]] = None,
    headers: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
    max_retries: int = MAX_RETRIES,
    base_delay: float = 0.15,
    rate_limiter: Optional[AsyncRateLimiter] = None,
) -> httpx.Response:
    """Execute an SEC EDGAR HTTP request with rate limiting and exponential backoff."""
    last_exc: Optional[BaseException] = None
    last_response: Optional[httpx.Response] = None

    effective_headers = dict(headers) if headers else {}
    has_override_ua = "User-Agent" in effective_headers
    override_ua_valid = bool(str(effective_headers.get("User-Agent") or "").strip())
    client_ua_valid = bool(str(client.headers.get("User-Agent") or "").strip())
    if (has_override_ua and not override_ua_valid) or (not has_override_ua and not client_ua_valid):
        effective_headers["User-Agent"] = get_sec_user_agent()

    for attempt in range(max_retries + 1):
        try:
            if rate_limiter is not None:
                await rate_limiter.acquire()

            response = await client.request(
                method,
                url,
                params=params,
                headers=effective_headers or None,
                timeout=timeout,
            )

            if response.status_code not in RETRYABLE_STATUS_CODES:
                return response

            last_response = response
            if attempt < max_retries:
                delay = base_delay * (2**attempt)
                await asyncio.sleep(delay)
        except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
            last_exc = exc
            if attempt < max_retries:
                delay = base_delay * (2**attempt)
                await asyncio.sleep(delay)
            else:
                raise

    if last_response is not None:
        return last_response
    assert last_exc is not None
    raise last_exc


def is_cik_input(value: str) -> bool:
    """Return True if the input string represents a numeric SEC CIK (with optional 'CIK' prefix)."""
    return bool(_CIK_INPUT_RE.match(value.strip()))


def normalize_cik(value: str | int) -> str:
    """Normalize a numeric CIK or 'CIK...' string to a 10-digit zero-padded string."""
    if isinstance(value, bool):
        raise ValueError("CIK cannot be a boolean.")
    if isinstance(value, int):
        if value <= 0 or value > 9_999_999_999:
            raise ValueError(f"Invalid CIK integer: {value}")
        return str(value).zfill(10)

    cleaned = str(value).strip()
    match = _CIK_INPUT_RE.match(cleaned)
    if not match:
        raise ValueError(f"Invalid SEC CIK format: {value!r}")

    numeric = int(match.group(1))
    if numeric <= 0:
        raise ValueError(f"SEC CIK must be a positive integer, got: {value!r}")
    return str(numeric).zfill(10)


def parse_date_to_iso(value: Any) -> Optional[str]:
    """Normalize SEC EDGAR date strings into ISO `YYYY-MM-DD`."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    iso_match = _ISO_DATE_PREFIX_RE.match(text)
    if iso_match:
        candidate = iso_match.group(1)
        try:
            datetime.strptime(candidate, "%Y-%m-%d")
            return candidate
        except ValueError:
            return None

    if _COMPACT_DATE_RE.match(text):
        try:
            return datetime.strptime(text, "%Y%m%d").strftime("%Y-%m-%d")
        except ValueError:
            return None

    return None


def build_sec_archive_url(
    cik10: str,
    accession_number: str,
    primary_document: Optional[str] = None,
) -> str:
    """Construct a direct SEC EDGAR Archive URL for a filing's primary document or index."""
    cik_int = int(normalize_cik(cik10))
    acc_raw = accession_number.strip()
    acc_nodash = acc_raw.replace("-", "")
    doc = (primary_document or "").strip().lstrip("/")
    if doc:
        return f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{doc}"
    return f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{acc_raw}-index.htm"
