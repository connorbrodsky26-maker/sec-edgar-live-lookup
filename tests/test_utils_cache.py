"""Unit tests for SEC HTTP helpers, rate limiter, CIK utilities, and TTLCache."""

from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

import httpx
import pytest

from src.cache import TTLCache
from src.utils import (
    DEFAULT_SEC_USER_AGENT,
    SEC_USER_AGENT,
    AsyncRateLimiter,
    build_sec_archive_url,
    create_http_client,
    get_sec_user_agent,
    is_cik_input,
    normalize_cik,
    parse_date_to_iso,
    request_with_retry,
)


class _FakeKVStore:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get_value(self, key: str) -> Any:
        return self.data.get(key)

    async def set_value(self, key: str, value: Any) -> None:
        self.data[key] = value


class TestSecUtils:
    def test_normalize_cik_and_is_cik_input(self) -> None:
        assert is_cik_input("320193") is True
        assert is_cik_input("0000320193") is True
        assert is_cik_input("CIK0000320193") is True
        assert is_cik_input("cik 320193") is True
        assert is_cik_input("AAPL") is False

        assert normalize_cik(320193) == "0000320193"
        assert normalize_cik("320193") == "0000320193"
        assert normalize_cik("CIK320193") == "0000320193"
        assert normalize_cik("0001045810") == "0001045810"

        for bad in ("", "AAPL", "0", 0, -5, True, "12345678901"):
            with pytest.raises(ValueError):
                normalize_cik(bad)  # type: ignore[arg-type]

    def test_build_sec_archive_url(self) -> None:
        url = build_sec_archive_url("0000320193", "0000320193-24-000123", "aapl-20240928.htm")
        assert url == (
            "https://www.sec.gov/Archives/edgar/data/320193/"
            "000032019324000123/aapl-20240928.htm"
        )

        index_url = build_sec_archive_url("320193", "0000320193-24-000123", None)
        assert index_url == (
            "https://www.sec.gov/Archives/edgar/data/320193/"
            "000032019324000123/0000320193-24-000123-index.htm"
        )

    def test_parse_date_to_iso(self) -> None:
        assert parse_date_to_iso("2025-08-01") == "2025-08-01"
        assert parse_date_to_iso("2025-08-01T14:30:00Z") == "2025-08-01"
        assert parse_date_to_iso("20250801") == "2025-08-01"
        assert parse_date_to_iso("2025-02-30") is None
        assert parse_date_to_iso("") is None
        assert parse_date_to_iso(None) is None

    async def test_http_client_enforces_sec_user_agent_and_retries(self) -> None:
        calls = 0
        seen_ua: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            seen_ua.append(request.headers.get("User-Agent", ""))
            if calls == 1:
                return httpx.Response(429, json={"error": "rate limited"})
            return httpx.Response(200, json={"ok": True})

        limiter = AsyncRateLimiter(max_requests=7, period_seconds=1.0)
        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            resp = await request_with_retry(
                client,
                "GET",
                "https://data.sec.gov/submissions/CIK0000320193.json",
                base_delay=0.01,
                rate_limiter=limiter,
            )

        assert resp.status_code == 200
        assert calls == 2
        assert SEC_USER_AGENT.startswith("SECEdgarLiveLookup/1.0 ")
        assert "USRecallShield" not in SEC_USER_AGENT
        assert all(ua == SEC_USER_AGENT for ua in seen_ua)

    async def test_user_agent_env_override_and_non_empty_enforcement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen_ua: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_ua.append(request.headers.get("User-Agent", ""))
            return httpx.Response(200, json={"ok": True})

        # Custom override via SEC_EDGAR_USER_AGENT
        custom_ua = "MyFinAgent/2.0 research@example.com"
        monkeypatch.setenv("SEC_EDGAR_USER_AGENT", custom_ua)
        assert get_sec_user_agent() == custom_ua

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            await request_with_retry(client, "GET", "https://data.sec.gov/test")
            # Explicit blank per-request User-Agent still falls back to active non-empty UA
            await request_with_retry(
                client,
                "GET",
                "https://data.sec.gov/test",
                headers={"User-Agent": "   "},
            )
        assert seen_ua == [custom_ua, custom_ua]

        # Blank env override falls back to DEFAULT_SEC_USER_AGENT
        monkeypatch.setenv("SEC_EDGAR_USER_AGENT", "   ")
        assert get_sec_user_agent() == DEFAULT_SEC_USER_AGENT
        async with create_http_client(
            transport=httpx.MockTransport(handler), headers={"User-Agent": ""}
        ) as client:
            await request_with_retry(client, "GET", "https://data.sec.gov/test")
        assert seen_ua[-1] == DEFAULT_SEC_USER_AGENT

    async def test_request_with_retry_exhausts_transient_timeout(self) -> None:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            raise httpx.ReadTimeout("simulated timeout")

        async with create_http_client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(httpx.ReadTimeout):
                await request_with_retry(
                    client,
                    "GET",
                    "https://data.sec.gov/test",
                    max_retries=1,
                    base_delay=0.01,
                )
        assert calls == 2

    async def test_async_rate_limiter_enforces_window(self) -> None:
        limiter = AsyncRateLimiter(max_requests=3, period_seconds=0.12)
        started = time.monotonic()
        await asyncio.gather(*(limiter.acquire() for _ in range(4)))
        elapsed = time.monotonic() - started
        # 4th acquire must wait for the 0.12s sliding window to free a slot
        assert elapsed >= 0.09

        with pytest.raises(ValueError):
            AsyncRateLimiter(max_requests=0)
        with pytest.raises(ValueError):
            AsyncRateLimiter(period_seconds=0)


class TestTTLCache:
    def test_memory_disk_and_expiry(self, tmp_path: Path) -> None:
        cache = TTLCache(cache_dir=tmp_path / "c", default_ttl=86400.0)
        cache.set("sec_tickers", {"AAPL": "0000320193"}, ttl=10.0, now=1000.0)
        assert cache.get("sec_tickers", now=1005.0) == {"AAPL": "0000320193"}

        # Fresh instance loads from disk
        cache2 = TTLCache(cache_dir=tmp_path / "c", default_ttl=86400.0)
        assert cache2.get("sec_tickers", now=1009.0) == {"AAPL": "0000320193"}

        # Expired entry returns None and cleans up
        assert cache2.get("sec_tickers", now=1011.0) is None

        cache.clear("sec_tickers")
        assert cache.get("sec_tickers", now=1005.0) is None

    async def test_kv_store_fallback(self, tmp_path: Path) -> None:
        kv = _FakeKVStore()
        cache1 = TTLCache(cache_dir=tmp_path / "c1")
        await cache1.set_with_kv_fallback(
            "sec_company_tickers",
            {"AAPL": {"cik": "0000320193"}},
            ttl=86400.0,
            kv_store=kv,
            now=2000.0,
        )

        # Second cache with empty local dir hits KV fallback
        cache2 = TTLCache(cache_dir=tmp_path / "c2")
        loaded = await cache2.get_with_kv_fallback(
            "sec_company_tickers",
            kv_store=kv,
            now=2100.0,
        )
        assert loaded == {"AAPL": {"cik": "0000320193"}}
        cache2.clear()
        assert cache2.get("sec_company_tickers", now=2100.0) is None
