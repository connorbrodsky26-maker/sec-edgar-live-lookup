# TASKS.md — `sec-edgar-live-lookup` Implementation Roadmap

- [x] **Task 1: Project Scaffold & MCP Schemas (`.actor/`)**
  - Create `.actor/actor.json` (Python 3.11+, Limited permissions for Apify MCP discovery), `.actor/dataset_schema.json`, `.actor/output_schema.json`, and `.actor/key_value_store_schema.json`.
  - Create `.actor/input_schema.json` with agent-friendly flat fields (`ticker_or_cik`, `form_types`, `include_financials`, `date_from`, `limit`).
  - Create `pyproject.toml`, `requirements.txt`, `Dockerfile`, `.gitignore`, `.dockerignore`, and install dependencies into `.venv`.

- [x] **Task 2: Ticker-to-CIK Resolver & TTL Cache (`src/utils.py`, `src/cache.py`, `src/sec_client.py`)**
  - Fetch and cache `https://www.sec.gov/files/company_tickers.json` (24-hour TTL) to resolve ticker symbols into 10-digit zero-padded CIK strings (`str(cik).zfill(10)`).
  - Enforce SEC custom `User-Agent` header and `<8` req/s async rate limiting across all requests.
  - Fetch `https://data.sec.gov/submissions/CIK{cik10}.json`, parse columnar `filings.recent` arrays, construct direct SEC Archive URLs, and filter by `form_types` and `date_from`.

- [x] **Task 3: Compact XBRL Financial Extractor (`src/xbrl.py`)**
  - When `include_financials=True`, query `https://data.sec.gov/api/xbrl/companyconcept/CIK{cik10}/us-gaap/{concept}.json` concurrently for `Revenues`, `NetIncomeLoss`, `Assets`, and `CashAndCashEquivalentsAtCarryingValue`.
  - Extract the most recent annual (`10-K`) and quarterly (`10-Q`) reported values cleanly and handle HTTP 404/missing concepts gracefully.

- [ ] **Task 4: Unified Pydantic Models & PPE Billing (`src/models.py`, `src/main.py`)**
  - Define strict Pydantic v2 models (`ActorInput`, `SecFilingRecord`, `KeyFinancials`, `SourceDiagnostic`, `RunSummary`).
  - Push each record with `await Actor.push_data(record.model_dump(), charged_event_name="sec-record")`, halting immediately if `ChargeResult.event_charge_limit_reached` triggers.
  - Write run summary and `key_financials` snapshot to Key-Value Store `"OUTPUT"`.

- [ ] **Task 5: Offline Unit Tests, Live Tests & Docs (`tests/`, `README.md`, `.github/workflows/deploy.yml`)**
  - Write offline fixtures and tests in `tests/` covering ticker-to-CIK zero-padding, form filtering, XBRL concept parsing, 404/invalid ticker errors, and `ACTOR_TEST_PAY_PER_EVENT=true` billing verification.
  - Add `@pytest.mark.live` integration test verifying `<4.0s` latency on `"AAPL"`.
  - Write MCP-optimized `README.md`, add `.github/workflows/deploy.yml`, run `pytest -v --cov=src` (`>85%` coverage), and write `RUN_REPORT.md`.
