# SEC EDGAR Live Lookup (`sec-edgar-live-lookup`)

**SEC EDGAR Live Lookup** is a real-time, zero-API-key async SEC EDGAR filings and compact US-GAAP XBRL financials engine that resolves stock tickers or CIKs, returns direct SEC Archive filing links (`8-K`, `10-K`, `10-Q`, Form `4`), and extracts latest annual and quarterly financial metrics in under 4 seconds. Built specifically for AI financial research, equity due-diligence, and **Apify Model Context Protocol (MCP)** agents, it avoids bulky ~5 MB `companyfacts` payloads and bills transparently per verified filing record via Apify Pay-Per-Event (PPE).

---

## SEC EDGAR Data Sources & Latency Architecture

| Data Layer | Official Public SEC Endpoint | Latency & Compliance Engineering |
| :--- | :--- | :--- |
| **Ticker-to-CIK Resolution** | `https://www.sec.gov/files/company_tickers.json` | 24-hour two-tier TTL cache (memory + disk + Apify KV Store fallback); automatic 10-digit zero-padding (`str(cik).zfill(10)`); share-class normalization (`BRK.B` <-> `BRK-B`); direct CIK inputs bypass the network call entirely. |
| **Recent Filings Feed** | `https://data.sec.gov/submissions/CIK{cik10}.json` | Parses columnar `filings.recent` arrays (including Form 8-K `items` event codes and human-readable event labels like `2.02: Results of Operations and Financial Condition`), filters by `form_types` (defaults to `["10-K", "10-Q", "8-K"]`; Form `"4"` is opt-in so high-volume insider trades don't crowd out core financial reports) and `date_from`, and builds direct SEC Archive document URLs. |
| **Compact US-GAAP XBRL** | `https://data.sec.gov/api/xbrl/companyconcept/CIK{cik10}/us-gaap/{concept}.json` | Concurrent fan-out for `Revenues` (with ordered multi-tag fallbacks covering ASC 606, `SalesRevenueNet`, and bank/financial tags `InterestAndDividendIncomeOperating` / `RevenuesNetOfInterestExpense`), `NetIncomeLoss`, `Assets`, and `CashAndCashEquivalentsAtCarryingValue`. Attached once on row 1 (and KV Store `OUTPUT`) by default (`attach_financials_to_all_rows: false`) to cut MCP token payload size by ~70–85%. |
| **SEC Fair Access Guardrails** | All `sec.gov` & `data.sec.gov` calls | Enforces a declared custom `User-Agent` header (`SECEdgarLiveLookup/1.0 connorbrodsky26@gmail.com`, overridable via `SEC_EDGAR_USER_AGENT`) and a sliding-window async rate limiter strictly under `8` requests/second. |

---

## Input Examples

All input fields are flat primitives optimized for reliable LLM and MCP tool invocation. By default, `form_types` focuses on core financial and material-event reports (`["10-K", "10-Q", "8-K"]`) — add `"4"` explicitly whenever you want insider trading disclosures.

### 1. Lookup by Stock Ticker with Compact XBRL Financials

```json
{
  "ticker_or_cik": "AAPL",
  "form_types": ["10-K", "10-Q", "8-K"],
  "include_financials": true,
  "attach_financials_to_all_rows": false,
  "date_from": "2024-01-01",
  "limit": 10
}
```

### 2. Insider Filings (Form 4 Opt-In) or Fast Filings-Only Lookup by CIK

```json
{
  "ticker_or_cik": "0001045810",
  "form_types": ["10-K", "10-Q", "8-K", "4"],
  "include_financials": false,
  "limit": 15
}
```

---

## Normalized Output Schema

Every dataset item conforms strictly to `SecFilingRecord` (`.actor/dataset_schema.json`), ordered newest `filing_date` first:

```json
{
  "uid": "a3f9c2d10b4e7a81",
  "cik": "0000320193",
  "ticker": "AAPL",
  "company_name": "Apple Inc.",
  "form": "8-K",
  "form_items": ["2.02", "9.01"],
  "filing_date": "2025-08-01",
  "report_date": "2025-06-28",
  "accession_number": "0000320193-25-000073",
  "description": "8-K — 2.02: Results of Operations and Financial Condition; 9.01: Financial Statements and Exhibits",
  "document_url": "https://www.sec.gov/Archives/edgar/data/320193/000032019325000073/aapl-20250628.htm",
  "key_financials": {
    "Revenues": {
      "concept": "Revenues",
      "annual": {
        "value": 391035000000,
        "unit": "USD",
        "form": "10-K",
        "filed": "2024-11-01",
        "end_date": "2024-09-28",
        "start_date": "2023-10-01",
        "fiscal_year": 2024,
        "fiscal_period": "FY",
        "accession_number": "0000320193-24-000123"
      },
      "quarterly": {
        "value": 94036000000,
        "unit": "USD",
        "form": "10-Q",
        "filed": "2025-08-01",
        "end_date": "2025-06-28",
        "start_date": "2025-03-30",
        "fiscal_year": 2025,
        "fiscal_period": "Q3",
        "accession_number": "0000320193-25-000073"
      }
    },
    "NetIncomeLoss": { "...": "..." },
    "Assets": { "...": "..." },
    "CashAndCashEquivalentsAtCarryingValue": { "...": "..." }
  }
}
```

### Run Diagnostics & Key Financials Snapshot (`OUTPUT` Key-Value Store Record)

Every run writes a compact `RunSummary` JSON object to the default Key-Value Store under key `"OUTPUT"` containing the resolved CIK/ticker, `key_financials` snapshot, per-endpoint latencies, Pay-Per-Event charge counts, and any warnings.

---

## Pay-Per-Event (PPE) Pricing (`sec-record`)

`sec-edgar-live-lookup` uses Apify **Pay-Per-Event** monetization with a single transparent billing unit:

- **Event name:** `sec-record`
- **When charged:** Exactly once per verified `SecFilingRecord` pushed to the default dataset via `Actor.push_data(record.model_dump(), charged_event_name="sec-record")`.
- **Zero charge on invalid input or unknown ticker:** Input validation (`ActorInput`) and ticker/CIK resolution execute **before** any event is charged.
- **Hard budget cap enforcement:** On every push, the Actor checks `ChargeResult.event_charge_limit_reached` (`ACTOR_MAX_TOTAL_CHARGE_USD`) and `ACTOR_MAX_PAID_DATASET_ITEMS`, halting immediately when a spend or item ceiling is reached and recording `charge_limit_reached: true` in `OUTPUT`.

---

## Apify MCP Server Integration

- **Limited Permissions:** Configured with `ACTOR_PERMISSION_LEVEL=LIMITED_PERMISSIONS` in `.actor/actor.json` for safe Apify MCP tool discovery.
- **Sub-4s Latency Budget:** Submissions and all 4 XBRL concept endpoints execute concurrently via `asyncio.gather` with zero headless browsers, proxies, or paid API keys.

```json
{
  "mcpServers": {
    "apify": {
      "command": "npx",
      "args": ["-y", "@apify/actors-mcp-server", "--actors", "your-username/sec-edgar-live-lookup"],
      "env": {
        "APIFY_TOKEN": "YOUR_APIFY_TOKEN"
      }
    }
  }
}
```

---

## Local Development & Verification

```bash
# Install dependencies
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt

# Run 100% offline unit + Pay-Per-Event subprocess test suite with coverage (>85%)
.venv/Scripts/python -m pytest -v --cov=src

# Run isolated live SEC EDGAR integration tests (< 4.0s latency check)
.venv/Scripts/python -m pytest -v -m live --no-cov
```
