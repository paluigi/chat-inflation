"""Guardrail + server query service + app routes (status, query, labels, agent SSE)."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from chat_inflation.app import create_app
from chat_inflation.config import AppConfig
from chat_inflation.guardrail import GuardrailViolationError, validate_and_bound_sql
from chat_inflation.query import QueryService

BASE = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"
LLM = "https://llm.example/v1"


def cfg_for(**llm) -> AppConfig:
    return AppConfig.from_dict(
        {
            "server": {"data_dir": "data"},
            "eurostat": {
                "base_url": BASE,
                "calendar_ics_url": "x",
                "user_agent": "t",
                "pause_s": 0,
            },
            "scope": {
                "hicp_units": ["RCH_A"],
                "ppi_units": ["PCH_SM"],
                "import_units": ["PCH_SM"],
                "import_cpa": ["CPA_B-D"],
                "ppi_nace": ["B-D"],
                "ppi_markets": [{"name": "total", "flow": "sts_inpp_m", "indicators": ["PRC_PRR"]}],
            },
            "query": {"max_rows": 50, "timeout_s": 5},
            "agent": {"per_ip_per_minute": 3, "global_per_minute": 10},
            "llm": {"max_tokens": 1000, **llm},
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


def test_guardrail_transpiles_to_postgres():
    from chat_inflation.query import to_postgres

    bounded = validate_and_bound_sql("SELECT * FROM hicp_latest LIMIT 10", 10)
    assert "LIMIT 10" in to_postgres(bounded).upper()


@pytest.mark.asyncio
async def test_query_service_runs_guarded_sql(test_db):
    import polars as pl

    cfg = cfg_for()
    service = QueryService(cfg, test_db)
    frame = pl.DataFrame(
        {
            "unit": ["RCH_A"] * 3,
            "item": ["TOTAL"] * 3,
            "geo": ["EA"] * 3,
            "period": ["2026-09", "2026-10", "2026-11"],
            "value": [3.8, 4.0, 3.7],
            "flag": ["", "", "e"],
        }
    )
    await test_db.replace_subset("hicp_latest", "EA", {}, frame)
    await test_db.write_labels({"geo": {"EA": "Euro area"}})
    result = await service.execute(
        "SELECT period, value FROM hicp_latest WHERE geo = 'EA' ORDER BY period DESC"
    )
    assert [r["period"] for r in result.rows] == ["2026-11", "2026-10", "2026-09"]
    assert result.columns == ["period", "value"] and result.row_count == 3 and not result.truncated
    bad = await service.execute("DELETE FROM hicp_latest")
    assert bad.error and "read-only" in bad.error
    missing = await service.execute("SELECT * FROM nope")
    assert missing.error
    labels = await service.execute("SELECT label FROM labels WHERE dim = 'geo' AND code = 'EA'")
    assert labels.rows == [{"label": "Euro area"}]
    assert "hicp_latest" in service.tables_description()


@pytest.fixture
def client(test_dsn, monkeypatch):
    monkeypatch.setenv("CHAT_INFLATION_SCHEDULER", "0")
    monkeypatch.setenv("LLM_BASE_URL", LLM)
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("DATABASE_URL", test_dsn)
    app = create_app(cfg_for(), enable_scheduler=False)
    with TestClient(app) as c:
        yield c


def test_health_status_and_static_placeholder(client):
    assert client.get("/healthz").json()["status"] == "ok"
    status = client.get("/api/status").json()
    assert status["version"] and "runs" in status and "latest_periods" in status
    assert client.get("/").status_code == 200  # placeholder JSON when web/ is missing


def test_query_and_labels_routes(client):
    assert client.post("/api/query", json={}).status_code == 422
    assert client.post("/api/query", json={"sql": "DROP TABLE hicp_latest"}).json()["error"]
    result = client.post("/api/query", json={"sql": "SELECT 1 AS n, 'x' AS s"}).json()
    assert result["rows"] == [{"n": 1, "s": "x"}] and result["row_count"] == 1
    assert client.get("/api/labels").status_code == 200


def test_agent_streams_tool_and_final(client):
    import respx

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        body = json.loads(request.content)
        seen["model"] = body["model"]
        if len(body["messages"]) == 2:  # system + user → ask for a tool
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {
                                            "name": "run_sql",
                                            "arguments": json.dumps({"sql": "SELECT 1 AS n"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"summary": "One row.", "views": []}),
                        }
                    }
                ]
            },
        )

    with respx.mock() as mock:
        mock.post(f"{LLM}/chat/completions").mock(side_effect=handler)
        r = client.post("/api/agent", json={"messages": [{"role": "user", "content": "test"}]})
    assert r.status_code == 200
    assert seen["auth"] == "Bearer test-key" and seen["model"] == "test-model"
    events = []
    for line in r.text.splitlines():
        if line.startswith("data:"):
            events.append(json.loads(line[5:]))
    types = [e["type"] for e in events]
    assert "step" in types and "tool" in types and "final" in types
    tool = next(e for e in events if e["type"] == "tool")
    assert tool["result"]["row_count"] == 1 and tool["result"]["rows"] == [{"n": 1}]
    final = next(e for e in events if e["type"] == "final")
    assert final["answer"]["summary"] == "One row."
    # the model only ever sees a compact preview, the browser gets full rows
    previews = [e["result"]["rows"] for e in events if e["type"] == "tool"]
    assert all(len(p) <= 25 for p in previews)


def test_agent_tool_errors_are_surfaced(client):
    import respx

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if len(body["messages"]) == 2:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {
                                            "name": "latest_inflation",
                                            "arguments": json.dumps({"geos": ["Atlantis"]}),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"summary": "failed gracefully", "views": []}),
                        }
                    }
                ]
            },
        )

    with respx.mock() as mock:
        mock.post(f"{LLM}/chat/completions").mock(side_effect=handler)
        r = client.post("/api/agent", json={"messages": [{"role": "user", "content": "test"}]})
    assert r.status_code == 200
    tool = next(
        json.loads(line[5:])
        for line in r.text.splitlines()
        if line.startswith("data:") and '"tool"' in line
    )
    assert tool["result"]["error"] and "Atlantis" in tool["result"]["error"]


def test_agent_rate_limit_per_ip(client):
    import respx

    with respx.mock() as mock:
        mock.post(f"{LLM}/chat/completions").respond(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": json.dumps({"summary": "s", "views": []})}}
                ]
            },
        )
        for _ in range(3):
            assert client.post("/api/agent", json={"messages": [{"role": "user", "content": "q"}]}).status_code == 200
        assert client.post("/api/agent", json={"messages": [{"role": "user", "content": "q"}]}).status_code == 429


def test_provider_failure_is_sanitised(client):
    import respx

    with respx.mock() as mock:
        mock.post(f"{LLM}/chat/completions").respond(401, json={"error": {"message": "bad key sk-123"}})
        r = client.post("/api/agent", json={"messages": [{"role": "user", "content": "q"}]})
    assert r.status_code == 200  # the stream starts, the error arrives as an event
    assert "sk-123" not in r.text and LLM not in r.text
    assert '"error"' in r.text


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


def test_prompt_builder_mentions_vintage_and_protocol():
    from chat_inflation.llm import PromptBuilder

    prompt = PromptBuilder(cfg_for()).build(
        {
            "latest_periods": {"hicp": {"latest": "2026-11"}},
            "next_releases": [{"day": "2027-01-06", "kind": "hicp_flash"}],
        },
        {"geo": {"EA": "Euro area"}, "item": {"TOTAL": "Total"}, "unit": {"RCH_A": "y/y"}},
        {"hicp_latest": "geo, unit, item, period, value, flag"},
    )
    assert "2026-11" in prompt and "hicp_flash" in prompt and "EA=Euro area" in prompt
    assert "PostgreSQL" in prompt and '"summary"' in prompt and "run_sql" in prompt
