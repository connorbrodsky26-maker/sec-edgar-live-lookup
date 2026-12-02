"""End-to-end Pay-Per-Event (PPE) subprocess and orchestrator tests (100% offline)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest

from src.main import PPE_EVENT_NAME, execute_sec_lookup, main as actor_main
from src.models import ActorInput, RunSummary, SecFilingRecord
from src.sec_client import SecEdgarError, TickerNotFoundError
from src.utils import SEC_USER_AGENT, create_http_client
from tests.conftest import load_json_fixture

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _FixtureSecServer:
    """Offline localhost HTTP server mimicking SEC EDGAR endpoints and User-Agent enforcement."""

    def __init__(self) -> None:
        tickers_fixture = load_json_fixture("company_tickers.json")
        submissions_fixture = load_json_fixture("submissions_aapl.json")
        xbrl_map = {
            "Revenues": load_json_fixture("xbrl_revenues.json"),
            "NetIncomeLoss": load_json_fixture("xbrl_net_income_loss.json"),
            "Assets": load_json_fixture("xbrl_assets.json"),
            "CashAndCashEquivalentsAtCarryingValue": load_json_fixture("xbrl_cash.json"),
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                # Enforce SEC EDGAR declared User-Agent policy just like sec.gov
                if self.headers.get("User-Agent") != SEC_USER_AGENT:
                    self._send_json(403, {"error": "Missing or invalid SEC User-Agent header"})
                    return

                parsed = urlparse(self.path)
                if parsed.path == "/files/company_tickers.json":
                    self._send_json(200, tickers_fixture)
                    return
                if parsed.path == "/submissions/CIK0000320193.json":
                    self._send_json(200, submissions_fixture)
                    return
                for concept, payload in xbrl_map.items():
                    if parsed.path == f"/xbrl/CIK0000320193/us-gaap/{concept}.json":
                        self._send_json(200, payload)
                        return

                self._send_json(404, {"error": "Not found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.fixture(scope="module")
def mock_sec_server() -> Any:
    server = _FixtureSecServer()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _run_actor_subprocess(
    run_dir: Path,
    server: _FixtureSecServer,
    actor_input: dict[str, Any],
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    kv_dir = run_dir / "storage" / "key_value_stores" / "default"
    kv_dir.mkdir(parents=True, exist_ok=True)
    (kv_dir / "INPUT.json").write_text(json.dumps(actor_input), encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(PROJECT_ROOT),
            "APIFY_LOCAL_STORAGE_DIR": str(run_dir / "storage"),
            "ACTOR_TEST_PAY_PER_EVENT": "true",
            "SEC_EDGAR_TICKERS_URL": f"{server.base_url}/files/company_tickers.json",
            "SEC_EDGAR_SUBMISSIONS_BASE_URL": f"{server.base_url}/submissions",
            "SEC_EDGAR_XBRL_BASE_URL": f"{server.base_url}/xbrl",
        }
    )
    if extra_env:
        env.update(extra_env)

    return subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "src" / "main.py")],
        cwd=str(run_dir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _read_dataset_items(dataset_dir: Path) -> list[dict[str, Any]]:
    if not dataset_dir.exists():
        return []
    items: list[dict[str, Any]] = []
    for file_path in sorted(dataset_dir.glob("*.json")):
        if file_path.name == "__metadata__.json":
            continue
        items.append(json.loads(file_path.read_text(encoding="utf-8")))
    return items


def _read_kv_json(kv_dir: Path, key: str) -> dict[str, Any]:
    for candidate in (kv_dir / key, kv_dir / f"{key}.json"):
        if candidate.exists():
            return json.loads(candidate.read_text(encoding="utf-8"))
    raise FileNotFoundError(f"KV key {key!r} not found in {kv_dir}")


class TestActorPPESubprocess:
    def test_e2e_ppe_dataset_charging_log_and_output_financials(
        self, tmp_path: Path, mock_sec_server: _FixtureSecServer
    ) -> None:
        run_dir = tmp_path / "run_aapl"
        result = _run_actor_subprocess(
            run_dir,
            mock_sec_server,
            {
                "ticker_or_cik": "AAPL",
                "form_types": ["8-K", "10-K", "10-Q", "4"],
                "include_financials": True,
                "limit": 10,
            },
        )
        assert result.returncode == 0, f"stderr:\n{result.stderr}\nstdout:\n{result.stdout}"

        dataset_items = _read_dataset_items(run_dir / "storage" / "datasets" / "default")
        assert len(dataset_items) == 5  # 5 matching filings when Form 4 is explicitly requested
        validated = [SecFilingRecord.model_validate(item) for item in dataset_items]
        assert all(r.cik == "0000320193" and r.ticker == "AAPL" for r in validated)
        # Default attach_financials_to_all_rows=False attaches key_financials only on row 0
        assert validated[0].key_financials is not None
        assert validated[0].key_financials.Revenues is not None
        assert validated[0].key_financials.Revenues.annual is not None
        assert validated[0].key_financials.Revenues.annual.value == 391035000000
        assert all(r.key_financials is None for r in validated[1:])
        # Verify 8-K item codes and enriched human-readable description in dataset
        eight_k = next(r for r in validated if r.form == "8-K")
        assert eight_k.form_items == ["2.02", "9.01"]
        assert "2.02: Results of Operations and Financial Condition" in (eight_k.description or "")

        charging_items = _read_dataset_items(run_dir / "storage" / "datasets" / "charging-log")
        sec_events = [e for e in charging_items if e.get("event_name") == PPE_EVENT_NAME]
        assert len(sec_events) == 5
        for entry in sec_events:
            assert entry["event_name"] == PPE_EVENT_NAME
            assert entry["charged_count"] == 1

        kv_dir = run_dir / "storage" / "key_value_stores" / "default"
        summary = RunSummary.model_validate(_read_kv_json(kv_dir, "OUTPUT"))
        assert summary.cik == "0000320193"
        assert summary.ticker == "AAPL"
        assert summary.records_returned == 5
        assert summary.records_charged == 5
        assert summary.charge_limit_reached is False
        assert summary.key_financials is not None
        assert summary.key_financials.Assets is not None
        assert summary.key_financials.Assets.annual is not None
        assert summary.key_financials.Assets.annual.value == 364980000000

    def test_e2e_ppe_charge_limit_enforced_by_usd_cap(
        self, tmp_path: Path, mock_sec_server: _FixtureSecServer
    ) -> None:
        # In Apify SDK local PPE test mode, each push charges $1 synthetic dataset-item + $1 sec-record = $2/item.
        # Setting ACTOR_MAX_TOTAL_CHARGE_USD=4 halts execution cleanly after 2 of 5 records.
        run_dir = tmp_path / "run_capped_usd"
        result = _run_actor_subprocess(
            run_dir,
            mock_sec_server,
            {"ticker_or_cik": "AAPL", "limit": 10},
            extra_env={"ACTOR_MAX_TOTAL_CHARGE_USD": "4"},
        )
        assert result.returncode == 0, f"stderr:\n{result.stderr}"

        dataset_items = _read_dataset_items(run_dir / "storage" / "datasets" / "default")
        charging_items = _read_dataset_items(run_dir / "storage" / "datasets" / "charging-log")
        sec_events = [e for e in charging_items if e.get("event_name") == PPE_EVENT_NAME]
        assert len(dataset_items) == 2
        assert len(sec_events) == 2

        summary = RunSummary.model_validate(
            _read_kv_json(run_dir / "storage" / "key_value_stores" / "default", "OUTPUT")
        )
        assert summary.records_returned == 2
        assert summary.records_charged == 2
        assert summary.charge_limit_reached is True

    def test_e2e_ppe_charge_limit_enforced_by_max_paid_dataset_items(
        self, tmp_path: Path, mock_sec_server: _FixtureSecServer
    ) -> None:
        run_dir = tmp_path / "run_capped_items"
        result = _run_actor_subprocess(
            run_dir,
            mock_sec_server,
            {"ticker_or_cik": "AAPL", "limit": 10},
            extra_env={"ACTOR_MAX_PAID_DATASET_ITEMS": "1"},
        )
        assert result.returncode == 0, f"stderr:\n{result.stderr}"

        dataset_items = _read_dataset_items(run_dir / "storage" / "datasets" / "default")
        charging_items = _read_dataset_items(run_dir / "storage" / "datasets" / "charging-log")
        sec_events = [e for e in charging_items if e.get("event_name") == PPE_EVENT_NAME]
        assert len(dataset_items) == 1
        assert len(sec_events) == 1

    def test_e2e_invalid_input_and_unknown_ticker_fail_before_charging(
        self, tmp_path: Path, mock_sec_server: _FixtureSecServer
    ) -> None:
        # 1. Missing required ticker_or_cik
        run_bad_input = tmp_path / "run_bad_input"
        res_bad = _run_actor_subprocess(run_bad_input, mock_sec_server, {})
        assert res_bad.returncode != 0
        assert _read_dataset_items(run_bad_input / "storage" / "datasets" / "default") == []
        assert _read_dataset_items(run_bad_input / "storage" / "datasets" / "charging-log") == []

        # 2. Unknown ticker (404)
        run_unknown = tmp_path / "run_unknown_ticker"
        res_unknown = _run_actor_subprocess(
            run_unknown, mock_sec_server, {"ticker_or_cik": "ZZZZZ"}
        )
        assert res_unknown.returncode != 0
        assert _read_dataset_items(run_unknown / "storage" / "datasets" / "charging-log") == []
        summary = RunSummary.model_validate(
            _read_kv_json(run_unknown / "storage" / "key_value_stores" / "default", "OUTPUT")
        )
        assert summary.records_charged == 0
        assert len(summary.warnings) == 1
        assert "ZZZZZ" in summary.warnings[0]


class TestOrchestratorInProcess:
    async def test_execute_sec_lookup_with_and_without_financials(
        self, monkeypatch: pytest.MonkeyPatch, mock_sec_server: _FixtureSecServer
    ) -> None:
        monkeypatch.setenv(
            "SEC_EDGAR_TICKERS_URL", f"{mock_sec_server.base_url}/files/company_tickers.json"
        )
        monkeypatch.setenv(
            "SEC_EDGAR_SUBMISSIONS_BASE_URL", f"{mock_sec_server.base_url}/submissions"
        )
        monkeypatch.setenv("SEC_EDGAR_XBRL_BASE_URL", f"{mock_sec_server.base_url}/xbrl")

        res_with = await execute_sec_lookup(
            ActorInput(ticker_or_cik="AAPL", include_financials=True, limit=3)
        )
        assert res_with.cik == "0000320193"
        assert res_with.ticker == "AAPL"
        assert len(res_with.records) == 3
        assert all(r.form != "4" for r in res_with.records)  # Default form_types excludes Form 4
        assert res_with.key_financials is not None
        assert res_with.records[0].key_financials is not None
        assert all(r.key_financials is None for r in res_with.records[1:])
        assert res_with.total_candidates == 4

        # Opting into attach_financials_to_all_rows=True repeats key_financials on every row
        res_all_rows = await execute_sec_lookup(
            ActorInput(
                ticker_or_cik="AAPL",
                include_financials=True,
                attach_financials_to_all_rows=True,
                limit=3,
            )
        )
        assert len(res_all_rows.records) == 3
        assert all(r.key_financials is not None for r in res_all_rows.records)

        res_without = await execute_sec_lookup(
            ActorInput(
                ticker_or_cik="320193",
                form_types=["10-K", "10-Q", "8-K", "4"],
                include_financials=False,
                date_from="2025-01-01",
            )
        )
        assert res_without.cik == "0000320193"
        assert res_without.ticker == "AAPL"
        assert res_without.key_financials is None
        assert len(res_without.records) == 4

    async def test_execute_sec_lookup_timeout_and_404_errors(self) -> None:
        def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("simulated SEC timeout")

        async with create_http_client(transport=httpx.MockTransport(timeout_handler)) as client:
            with pytest.raises(SecEdgarError):
                await execute_sec_lookup(
                    ActorInput(ticker_or_cik="320193", include_financials=False),
                    client=client,
                    timeout_seconds=0.5,
                )

        def not_found_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"error": "not found"})

        async with create_http_client(transport=httpx.MockTransport(not_found_handler)) as client:
            with pytest.raises(TickerNotFoundError):
                await execute_sec_lookup(
                    ActorInput(ticker_or_cik="0009999999", include_financials=False),
                    client=client,
                )

    async def test_main_in_process_for_coverage(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        mock_sec_server: _FixtureSecServer,
    ) -> None:
        storage_dir = tmp_path / "inproc_storage"
        kv_dir = storage_dir / "key_value_stores" / "default"
        kv_dir.mkdir(parents=True, exist_ok=True)
        (kv_dir / "INPUT.json").write_text(
            json.dumps(
                {
                    "ticker_or_cik": "AAPL",
                    "form_types": ["10-K", "10-Q"],
                    "include_financials": True,
                    "limit": 2,
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setenv("APIFY_LOCAL_STORAGE_DIR", str(storage_dir))
        monkeypatch.setenv("ACTOR_TEST_PAY_PER_EVENT", "true")
        monkeypatch.setenv(
            "SEC_EDGAR_TICKERS_URL", f"{mock_sec_server.base_url}/files/company_tickers.json"
        )
        monkeypatch.setenv(
            "SEC_EDGAR_SUBMISSIONS_BASE_URL", f"{mock_sec_server.base_url}/submissions"
        )
        monkeypatch.setenv("SEC_EDGAR_XBRL_BASE_URL", f"{mock_sec_server.base_url}/xbrl")
        monkeypatch.delenv("ACTOR_MAX_PAID_DATASET_ITEMS", raising=False)
        monkeypatch.delenv("ACTOR_MAX_TOTAL_CHARGE_USD", raising=False)

        with pytest.raises(SystemExit) as exc_info:
            await actor_main()
        assert exc_info.value.code == 0

        summary = RunSummary.model_validate(_read_kv_json(kv_dir, "OUTPUT"))
        assert summary.cik == "0000320193"
        assert summary.records_returned == 2
        assert summary.records_charged == 2
        assert summary.key_financials is not None
