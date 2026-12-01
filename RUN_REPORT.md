# `sec-edgar-live-lookup` — Build & Verification Report

- **Branch:** `auto/overnight-build` (all 5 roadmap tasks completed and checked off in `TASKS.md`)
- **Runtime:** Python 3.14.7, `apify 3.4.1`, `httpx 0.29.0`, `pydantic 2.14.4`, `rapidfuzz 3.14.6`
- **External Paid APIs / Headless Browsers:** None (100% pure async Python against public SEC EDGAR APIs)
- **SEC Fair Access Compliance:** Every outgoing request enforces `User-Agent: USRecallShield-EDGAR/1.0 connorbrodsky26@gmail.com` and an async sliding-window rate limiter (`<= 7` requests/second, strictly under the `< 8` req/s guardrail).

---

## 1. Test Suite & Coverage Summary

### Offline Suite (`pytest -v --cov=src`)
- **Result:** `36 passed, 2 deselected (@pytest.mark.live), 0 failed` (exit code `0`)
- **Total Coverage on `src/`:** **88.01%** (exceeds 85.0% target)

| Module | Statements | Missed | Coverage |
| :--- | ---: | ---: | ---: |
| `src/__init__.py` | 1 | 0 | 100% |
| `src/models.py` | 144 | 5 | 97% |
| `src/utils.py` | 119 | 10 | 92% |
| `src/cache.py` | 89 | 8 | 91% |
| `src/sec_client.py` | 175 | 22 | 87% |
| `src/xbrl.py` | 148 | 19 | 87% |
| `src/main.py` | 133 | 33 | 75% *(additional subprocess PPE paths verified via `test_actor_ppe.py`)* |
| **TOTAL** | **809** | **97** | **88.01%** |

### Pay-Per-Event (PPE) Subprocess Verification (`tests/test_actor_ppe.py`)
- Executed `src/main.py` in isolated subprocesses with `ACTOR_TEST_PAY_PER_EVENT=true` against a localhost fixture SEC HTTP server (which strictly rejects requests missing the declared SEC `User-Agent` with HTTP 403):
  - Verified `storage/datasets/default/` contains schema-valid `SecFilingRecord` items with zero-padded CIKs, direct SEC Archive URLs, and attached `key_financials`.
  - Verified `storage/datasets/charging-log/` logs exact `sec-record` events matching the pushed dataset count.
  - Verified `ACTOR_MAX_TOTAL_CHARGE_USD` (`ChargeResult.event_charge_limit_reached`) and `ACTOR_MAX_PAID_DATASET_ITEMS` halt pushing immediately when spend/item caps are reached and set `charge_limit_reached: true` in `OUTPUT`.
  - Verified invalid input (`{}`) and unknown ticker (`"ZZZZZ"`, HTTP 404) exit non-zero with **0 charged events** and diagnostic warnings saved to `OUTPUT`.

---

## 2. Live SEC EDGAR Integration & Measured Latency (`pytest -v -m live --no-cov`)

- **Result:** `2 passed, 0 failed` in **1.26s combined** (well under the `4.0s` MCP latency budget).

| Scenario | Status | Measured Latency | Records Returned (Candidates) | Notes |
| :--- | :--- | ---: | ---: | :--- |
| **`AAPL` (Ticker + Submissions + 4 XBRL concepts)** | `ok` | `409.48 ms` | 10 (747) | Resolved `AAPL` -> `0000320193`; detected stale pre-ASC-606 `us-gaap:Revenues` (FY2018) and upgraded automatically to `RevenueFromContractWithCustomerExcludingAssessedTax` in `39.15 ms` (FY2026 annual + Q3 quarterly). |
| **`0001045810` / `NVDA` (Direct CIK + Submissions + 4 XBRL concepts)** | `ok` | `155.65 ms` | 5 (644) | Direct CIK bypassed `company_tickers.json` network call; all 4 XBRL concepts (`Revenues`, `NetIncomeLoss`, `Assets`, `CashAndCashEquivalentsAtCarryingValue`) populated concurrently. |

---

## 3. Blocked Items & Notes

- **Roadmap Tasks (1–5):** **0 blocked tasks**. All 5 tasks passed offline and live verification and were committed atomically on `auto/overnight-build`.
- **Reference Repository Note:** The sibling `us-recall-shield` codebase is located in `../fda-recall-actor` and was mirrored directly for `.actor/` schemas, `pyproject.toml`, `src/cache.py`, Pydantic v2 patterns, PPE billing enforcement, and `.github/workflows/deploy.yml`.
