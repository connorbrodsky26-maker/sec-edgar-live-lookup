# AGENTS.md — Engineering Guardrails for `sec-edgar-live-lookup`

All agents and contributors working in this repository MUST strictly adhere to these non-negotiable guardrails:

1. **Git Discipline:**
   - Work exclusively on branch `auto/overnight-build`. Never touch `main`.
   - Commit each completed task from `TASKS.md` as a separate, atomic commit using conventional prefixes (`feat: ...`, `test: ...`, `docs: ...`, `chore: ...`).
   - Check off each task `[x]` in `TASKS.md` only after its implementation and tests pass.

2. **Zero Paid APIs & Sub-4s MCP Latency:**
   - Use pure async Python (`apify`, `httpx`, `pydantic`, `rapidfuzz`, `pytest`, `pytest-asyncio`, `pytest-cov`).
   - Do NOT use Playwright, Selenium, headless browsers, proxies, or paid LLM API keys.
   - Total Actor execution (submissions + concurrent XBRL concept lookups) must complete in under `4.0` seconds so Apify MCP tool calls never time out.

3. **SEC EDGAR Fair Access Compliance:**
   - Every HTTP request to `sec.gov` and `data.sec.gov` MUST include a declared custom `User-Agent` header (default `SECEdgarLiveLookup/1.0 connorbrodsky26@gmail.com`, optionally overridable via `SEC_EDGAR_USER_AGENT` while still enforcing a non-empty value).
   - Stay strictly under `8` requests/second via the shared async rate limiter so SEC EDGAR never blocks requests with HTTP 403.

4. **Strict Test-Driven Loop & Offline Reliability:**
   - Never weaken, skip, or delete test assertions to make a suite pass.
   - All unit and Pay-Per-Event tests must run 100% offline using realistic mocked `httpx` / localhost fixtures stored in `tests/fixtures/`.
   - Keep live endpoint checks isolated in `tests/test_live_integration.py` marked with `@pytest.mark.live`.
   - Maintain `>85%` offline `pytest` coverage on `src/`.
