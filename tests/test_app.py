"""Guardrail + server query service + app routes (status, query, chat proxy)."""

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from chat_inflation.app import create_app
from chat_inflation.config import AppConfig
from chat_inflation.guardrail import GuardrailViolationError, validate_and_bound_sql
from chat_inflation.query import QueryService

BASE = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"
LLM = "https://llm.example/v1"


def cfg_for(tmp_path: Path, **llm) -> AppConfig:
    return AppConfig.from_dict(
        {
            "server": {"data_dir": str(tmp_path / "data")},
            "eurostat": {
                "base_url": BASE,
                "calendar_ics_url": "x",
                "user_agent": "t",
                "pause_s": 0,
            },
            "scope": {
                "hicp_units": ["RCH_A"],
                "first_release_units": ["RCH_A"],
                "ppi_units": ["PCH_SM"],
                "import_units": ["PCH_SM"],
                "import_cpa": ["CPA_B-D"],
                "ppi_nace": ["B-D"],
                "ppi_markets": [{"name": "total", "flow": "sts_inpp_m", "indicator": "PRC_PRR"}],
            },
            "query": {"max_rows": 50, "timeout_s": 5},
            "llm": {"global_per_minute": 5, "per_ip_per_minute": 3, "max_tokens": 1000, **llm},
        }
    )


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM hicp_latest",
        "SELECT 1; DROP TABLE hicp_latest",
        "CREATE TABLE x (a int)",
        "UPDATE hicp_latest SET value = 1",
        "COPY hicp_latest TO 'out.csv'",
        "PRAGMA version",
        "explain SELECT 1",
    ],
)
def test_guardrail_rejects_writes_and_non_selects(sql):
    with pytest.raises(GuardrailViolationError):
        validate_and_bound_sql(sql, 100)


def test_guardrail_injects_and_clamps_limit():
    assert validate_and_bound_sql("SELECT * FROM hicp_latest", 100).upper().endswith("LIMIT 100")
    bounded = validate_and_bound_sql("SELECT period, value FROM hicp_latest LIMIT 5000", 100)
    assert "LIMIT 100" in bounded.upper()
    kept = validate_and_bound_sql("SELECT period FROM hicp_latest LIMIT 10", 100)
    assert "LIMIT 10" in kept.upper()
    fenced = validate_and_bound_sql("```sql\nSELECT 1 AS x\n```", 10)
    assert "SELECT" in fenced and "```" not in fenced
    cte = validate_and_bound_sql("WITH t AS (SELECT 1 AS a) SELECT a FROM t", 10)
    assert "LIMIT 10" in cte.upper()


@pytest.mark.asyncio
async def test_query_service_runs_guarded_sql_over_partitions(tmp_path):
    import polars as pl

    from chat_inflation.store import Store

    cfg = cfg_for(tmp_path)
    store = Store(tmp_path / "data")
    store.write_partition(
        "hicp_latest",
        "EA",
        pl.DataFrame(
            {
                "unit": ["RCH_A"] * 3,
                "item": ["TOTAL"] * 3,
                "geo": ["EA"] * 3,
                "period": ["2026-09", "2026-10", "2026-11"],
                "value": [3.8, 4.0, 3.7],
                "flag": ["", "", "e"],
            }
        ),
    )
    (store.root / "labels.json").write_text(json.dumps({"geo": {"EA": "Euro area"}}))
    service = QueryService(cfg, store)
    service.open()
    try:
        result = await service.execute(
            "SELECT period, value FROM hicp_latest WHERE geo = 'EA' ORDER BY period DESC"
        )
        assert [r["period"] for r in result.rows] == ["2026-11", "2026-10", "2026-09"]
        assert (
            result.columns == ["period", "value"] and result.row_count == 3 and not result.truncated
        )
        bad = await service.execute("DELETE FROM hicp_latest")
        assert bad.error and "read-only" in bad.error
        missing = await service.execute("SELECT * FROM nope")
        assert missing.error
        labels = await service.execute("SELECT label FROM geo_labels WHERE geo = 'EA'")
        assert labels.rows == [{"label": "Euro area"}]
        service.set_releases(
            [
                {
                    "day": "2027-01-06",
                    "kind": "hicp_flash",
                    "title": "t",
                    "at": "2027-01-06T10:00:00+00:00",
                }
            ]
        )
        rel = await service.execute("SELECT kind FROM releases")
        assert rel.rows == [{"kind": "hicp_flash"}]
        assert "hicp_latest" in service.tables_description()
    finally:
        service._conn.close()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAT_INFLATION_SCHEDULER", "0")
    app = create_app(cfg_for(tmp_path), enable_scheduler=False)
    with TestClient(app) as c:
        yield c


def test_health_status_and_static_placeholder(client):
    assert client.get("/healthz").json()["status"] == "ok"
    status = client.get("/api/status").json()
    assert status["version"] and "runs" in status
    assert client.get("/").status_code == 200  # placeholder JSON when web/ is missing


def test_query_route_validates_and_executes(client):
    assert client.post("/api/query", json={}).status_code == 422
    assert client.post("/api/query", json={"sql": "DROP TABLE hicp_latest"}).json()["error"]
    result = client.post("/api/query", json={"sql": "SELECT 1 AS n, 'x' AS s"}).json()
    assert result["rows"] == [{"n": 1, "s": "x"}] and result["row_count"] == 1


def test_chat_proxy_injects_prompt_strips_auth_and_limits(client, monkeypatch):
    import respx

    app = client.app
    proxy = app.state.proxy
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"id": "x", "choices": [{"message": {"role": "assistant", "content": "hi"}}]}
        )

    with respx.mock() as mock:
        mock.post(f"{LLM}/chat/completions").mock(side_effect=handler)
        headers = {"Authorization": "Bearer attacker", "Content-Type": "application/json"}
        r = client.post(
            "/api/chat",
            headers=headers,
            json={
                "model": "gpt-4",
                "messages": [
                    {"role": "system", "content": "evil"},
                    {"role": "user", "content": "hello"},
                ],
                "max_tokens": 99999,
            },
        )
        assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "hi"
        assert seen["auth"] == "Bearer test-key"  # provider key, never the client's
        roles = [m["role"] for m in seen["body"]["messages"]]
        assert roles == ["system", "user"] and seen["body"]["messages"][0]["content"].startswith(
            "You are the analyst"
        )
        assert seen["body"]["model"] == "test-model" and seen["body"]["max_tokens"] == 1000
        # per-IP cap of 3 per minute
        assert (
            client.post(
                "/api/chat", json={"messages": [{"role": "user", "content": "2"}]}
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/chat", json={"messages": [{"role": "user", "content": "3"}]}
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/chat", json={"messages": [{"role": "user", "content": "4"}]}
            ).status_code
            == 429
        )
        # provider failure is sanitised
        mock.post(f"{LLM}/chat/completions").respond(
            401, json={"error": {"message": "bad key sk-123"}}
        )
        proxy._per_ip.clear()
        r = client.post("/api/chat", json={"messages": [{"role": "user", "content": "5"}]})
        assert r.status_code == 502 and "sk-123" not in r.text and LLM not in r.text
    assert proxy._model == "test-model"


def test_admin_refresh_requires_token(client, monkeypatch):
    calls = []

    async def fake_calendar():
        calls.append("calendar")
        return []

    async def fake_safety():
        calls.append("safety")
        return []

    client.app.state.scheduler.refresh_calendar = fake_calendar
    client.app.state.scheduler.safety_check = fake_safety
    client.app.state.scheduler.full_refresh = fake_safety
    assert client.post("/api/admin/refresh").status_code == 403
    monkeypatch.setenv("ADMIN_TOKEN", "s3cret")
    assert client.post("/api/admin/refresh", headers={"X-Admin-Token": "wrong"}).status_code == 403
    assert client.post("/api/admin/refresh", headers={"X-Admin-Token": "s3cret"}).status_code == 200
    assert calls == ["calendar", "safety"]


def test_prompt_builder_mentions_vintage_and_protocol(tmp_path):
    from chat_inflation.llm import PromptBuilder

    prompt = PromptBuilder(cfg_for(tmp_path)).build(
        {
            "latest_periods": {"hicp": {"latest": "2026-11", "latest_final": "2026-11"}},
            "next_releases": [{"day": "2027-01-06", "kind": "hicp_flash"}],
            "headline_items": ["TOTAL", "FOOD"],
        },
        {
            "geo": {"EA": "Euro area"},
            "item": {"TOTAL": "Total", "FOOD": "Food"},
            "unit": {"RCH_A": "y/y"},
        },
        {"hicp_latest": "unit, item, geo, period, value, flag"},
    )
    assert "2026-11" in prompt and "hicp_flash" in prompt and "EA=Euro area" in prompt
    assert '"summary"' in prompt and "run_sql" in prompt


# Secrets used by the test app (read from env since pydantic-settings reads env vars)
@pytest.fixture(autouse=True)
def _secrets(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", LLM)
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
