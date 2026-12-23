"""Agent unit tests: final-answer parsing and typed tools against the PostgreSQL test DB."""

import json

import polars as pl
import pytest

from chat_inflation.agent import ToolContext, execute_tool, parse_final
from chat_inflation.query import QueryService


def make_ctx(test_db) -> ToolContext:
    return ToolContext(
        db=test_db,
        queries=QueryService(cfg_for(), test_db),
        labels={
            "geo": {"EA": "Euro area", "DE": "Germany", "EA21": "Euro area – 21 countries (from 2026)"},
            "coicop18": {"TOTAL": "Total", "CP01": "Food", "CP04": "Housing"},
            "unit": {"RCH_A": "y/y"},
        },
        latest={"hicp": {"latest": "2026-11"}, "ppi": "2026-10"},
        today="2026-12-23",
    )


def cfg_for():
    from chat_inflation.config import AppConfig

    return AppConfig.from_dict(
        {
            "server": {"data_dir": "data"},
            "eurostat": {"base_url": "x", "calendar_ics_url": "x", "user_agent": "t", "pause_s": 0},
            "scope": {
                "hicp_units": ["RCH_A", "I25"],
                "ppi_units": ["PCH_SM"],
                "import_units": ["PCH_SM"],
                "import_cpa": ["CPA_B-D"],
                "ppi_nace": ["B-D"],
                "ppi_markets": [{"name": "total", "flow": "sts_inpp_m", "indicators": ["PRC_PRR"]}],
            },
            "query": {"max_rows": 50, "timeout_s": 5},
        }
    )


async def seed_hicp(db):
    frame = pl.DataFrame(
        {
            "geo": ["EA"] * 2,
            "unit": ["RCH_A", "RCH_A"],
            "item": ["TOTAL", "TOTAL"],
            "period": ["2026-10", "2026-11"],
            "value": [4.0, 3.7],
            "flag": ["", "e"],
        }
    )
    await db.replace_subset("hicp_latest", "EA", {}, frame)


def test_parse_final_variants():
    direct = parse_final('{"summary": "Inflation is 3.7%.", "views": [{"kind": "bar", "result": "r1"}]}')
    assert direct["summary"] == "Inflation is 3.7%." and direct["views"][0]["result"] == "r1"
    fenced = parse_final('Here you go:\n```json\n{"summary": "ok", "views": []}\n```')
    assert fenced["summary"] == "ok"
    embedded = parse_final('Sure! {"summary": "embedded"} hope it helps')
    assert embedded["summary"] == "embedded"
    text = parse_final("Just a plain answer without JSON.")
    assert text["summary"] == "Just a plain answer without JSON." and text["views"] == []


@pytest.mark.asyncio
async def test_latest_inflation_and_compare_geos(test_db):
    await seed_hicp(test_db)
    ctx = make_ctx(test_db)
    result = await execute_tool("latest_inflation", {"geos": ["Euro area"], "months": 2}, ctx)
    assert not result.error and result.row_count == 2
    assert result.title.startswith("Latest HICP RCH_A")
    compare = await execute_tool("compare_geos", {}, ctx)
    assert not compare.error and compare.rows[0]["geo"] == "EA"


@pytest.mark.asyncio
async def test_contributions_monthly_matches_weight_share(test_db):
    # headline 3.7 in 2026-11; weights: CP01 150, CP04 100 → contributions 1.5 and 1.0;
    # the two components carry 250 of TOTAL's 1000 → the 1.2 pp residual is an OTHERS row
    rates = pl.DataFrame(
        {
            "geo": ["EA"] * 3,
            "unit": ["RCH_A"] * 3,
            "item": ["TOTAL", "CP01", "CP04"],
            "period": ["2026-11"] * 3,
            "value": [3.7, 10.0, 10.0],
            "flag": ["", "", ""],
        }
    )
    await test_db.replace_subset("hicp_latest", "EA", {}, rates)
    weights = pl.DataFrame(
        {
            "geo": ["EA"] * 3,
            "item": ["TOTAL", "CP01", "CP04"],
            "year": [2026] * 3,
            "weight": [1000.0, 150.0, 100.0],
            "flag": ["", "", ""],
        }
    )
    await test_db.replace_subset("hicp_weights", "EA", {}, weights)
    ctx = make_ctx(test_db)
    result = await execute_tool("contributions", {"period": "2026-11"}, ctx)
    assert not result.error
    by_item = {r["item"]: r["contribution_pp"] for r in result.rows}
    assert by_item["CP01"] == 1.5 and by_item["CP04"] == 1.0
    assert by_item["OTHERS"] == 1.2
    assert by_item["SUM"] == 3.7


@pytest.mark.asyncio
async def test_contributions_monthly_redistributes_when_weights_complete(test_db):
    # components carry TOTAL's whole weight (700 + 300 = 1000): raw contributions
    # 7.0 + 1.5 = 8.5 vs published rate 9.0 → the 0.5 pp residual is spread
    # proportionally to weights (0.35 / 0.15) so the sum matches the rate
    rates = pl.DataFrame(
        {
            "geo": ["EA"] * 3,
            "unit": ["RCH_A"] * 3,
            "item": ["TOTAL", "CP01", "CP04"],
            "period": ["2026-11"] * 3,
            "value": [9.0, 10.0, 5.0],
            "flag": ["", "", ""],
        }
    )
    await test_db.replace_subset("hicp_latest", "EA", {}, rates)
    weights = pl.DataFrame(
        {
            "geo": ["EA"] * 3,
            "item": ["TOTAL", "CP01", "CP04"],
            "year": [2026] * 3,
            "weight": [1000.0, 700.0, 300.0],
            "flag": ["", "", ""],
        }
    )
    await test_db.replace_subset("hicp_weights", "EA", {}, weights)
    ctx = make_ctx(test_db)
    result = await execute_tool("contributions", {"period": "2026-11"}, ctx)
    assert not result.error
    by_item = {r["item"]: r["contribution_pp"] for r in result.rows}
    assert "OTHERS" not in by_item
    assert by_item["CP01"] == 7.35 and by_item["CP04"] == 1.65
    assert by_item["SUM"] == 9.0


@pytest.mark.asyncio
async def test_contributions_annual_uses_both_weight_years(test_db):
    # annual-average indices: CP01 110 (t) vs 100 (t-1), aggregate 105 vs 100
    # weights: t-1 = 200 (per mille), t = 220
    # contribution = 100 * ((220/1000)*110 - (200/1000)*100) / 100 = 100 * (24.2 - 20)/100 = 4.2
    idx = pl.DataFrame(
        {
            "geo": ["EA"] * 4,
            "unit": ["I25"] * 4,
            "item": ["CP01", "CP01", "TOTAL", "TOTAL"],
            "period": ["2025-06", "2026-06", "2025-06", "2026-06"],
            "value": [100.0, 110.0, 100.0, 105.0],
            "flag": ["", "", "", ""],
        }
    )
    await test_db.replace_subset("hicp_latest", "EA", {}, idx)
    weights = pl.DataFrame(
        {
            "geo": ["EA"] * 4,
            "item": ["TOTAL", "TOTAL", "CP01", "CP01"],
            "year": [2025, 2026, 2025, 2026],
            "weight": [1000.0, 1000.0, 200.0, 220.0],
            "flag": ["", "", "", ""],
        }
    )
    await test_db.replace_subset("hicp_weights", "EA", {}, weights)
    ctx = make_ctx(test_db)
    result = await execute_tool("contributions", {"level": "annual", "year": 2026}, ctx)
    assert not result.error, result.error
    row = result.rows[0]
    assert row["item"] == "CP01" and abs(float(row["contribution_pp"]) - 4.2) < 0.01
    # CP01 carries 220 of TOTAL's 1000 → published rate 5.0 (= 100·(105−100)/100) leaves
    # a 0.8 pp residual, reported as OTHERS; the SUM row matches the published rate
    by_item = {r["item"]: r["contribution_pp"] for r in result.rows}
    assert abs(float(by_item["OTHERS"]) - 0.8) < 0.01
    assert abs(float(by_item["SUM"]) - 5.0) < 0.01


@pytest.mark.asyncio
async def test_search_items_and_release_calendar(test_db):
    await test_db.write_labels({"item": {"CP0111": "Bread", "CP0113": "Rice"}})
    ctx = make_ctx(test_db)
    result = await execute_tool("search_items", {"query": "bread"}, ctx)
    assert not result.error and result.rows == [{"code": "CP0111", "label": "Bread"}]
    empty = await execute_tool("release_calendar", {}, ctx)
    assert not empty.error and empty.row_count == 0


@pytest.mark.asyncio
async def test_unknown_tool_and_invalid_args_fail_cleanly(test_db):
    ctx = make_ctx(test_db)
    unknown = await execute_tool("nope", {}, ctx)
    assert unknown.error == "Unknown tool nope"
    bad = await execute_tool("latest_inflation", {"geos": []}, ctx)
    assert bad.error and "geos" in bad.error
    assert json.dumps(ctx.queries.tables_description())  # docs are JSON-serialisable
