"""Ingest pipeline against mocked Eurostat responses (real fixtures) and the PostgreSQL test DB."""

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest
import respx

from chat_inflation.config import AppConfig
from chat_inflation.eurostat import EurostatClient
from chat_inflation.ingest import Ingestor

BASE = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"
FIXTURES = Path(__file__).parent / "fixtures"
FLOWS = {
    "prc_hicp_minr": "prc_hicp_minr_ea.json",
    "prc_hicp_iw": "prc_hicp_iw_ea.json",
    "sts_inpp_m": "sts_inpp_m_ea20.json",
    "sts_inppd_m": "sts_inppd_m_ea20.json",
    "sts_inppnd_m": "sts_inppnd_m_ea20.json",
    "sts_inpi_m": "sts_inpi_m_ea20.json",
}
PER_UNIT = {"prc_hicp_minr"}


def make(db, tmp_path: Path) -> Ingestor:
    cfg = AppConfig.from_dict(
        {
            "server": {"data_dir": str(tmp_path / "data")},
            "eurostat": {
                "base_url": BASE,
                "calendar_ics_url": "x",
                "user_agent": "t",
                "pause_s": 0,
                "timeout_s": 5,
            },
            "scope": {
                "exclude_geos": ["UK", "US"],
                "hicp_units": ["RCH_A", "RCH_M", "I15", "I25"],
                "ppi_units": ["PCH_SM", "PCH_PRE", "I15", "I21"],
                "import_units": ["PCH_SM", "PCH_PRE", "I15", "I21"],
                "import_flow": "sts_inpi_m",
                "import_indicators": ["PRC_IMP", "PRC_IMP_EU"],
                "import_cpa": ["CPA_B-D", "CPA_C"],
                "ppi_nace": ["B-D", "C"],
                "ppi_markets": [
                    {"name": "total", "flow": "sts_inpp_m", "indicators": ["PRC_PRR"]},
                    {"name": "domestic", "flow": "sts_inppd_m", "indicators": ["PRC_PRR_DOM"]},
                    {
                        "name": "non_domestic",
                        "flow": "sts_inppnd_m",
                        "indicators": ["PRC_PRR_NDOM", "PRC_PRR_NDOM_EU"],
                    },
                ],
            },
            "ingest": {"lookback_months": 15, "archive_raw": True},
        }
    )
    return Ingestor(cfg, EurostatClient(cfg.eurostat), db, tmp_path / "data")


def fixture_payload(flow: str) -> dict:
    return json.loads((FIXTURES / FLOWS[flow]).read_text())


def filter_payload(payload: dict, dim: str, codes: list[str]) -> dict:
    """Restrict a JSON-stat payload to requested codes of one dimension (mimics the API)."""
    sizes, ids = payload["size"], payload["id"]
    cats = payload["dimension"][dim]["category"]["index"]
    stride = 1
    for s in sizes[ids.index(dim) + 1 :]:
        stride *= s
    codes_in_order = list(cats)
    out = {
        k: v
        for k, v in payload["value"].items()
        if codes_in_order[int(k) // stride % sizes[ids.index(dim)]] in codes
    }
    status = {k: v for k, v in payload.get("status", {}).items() if k in out}
    return {**payload, "value": out, "status": status}


@pytest.fixture
async def mocked():
    with respx.mock(base_url=BASE, assert_all_called=False) as mock:
        routes = {}
        for flow in FLOWS:
            payload = fixture_payload(flow)
            route = mock.get(f"/{flow}")
            if flow in PER_UNIT:
                route.side_effect = lambda req, p=payload: httpx.Response(
                    200, json=filter_payload(p, "unit", req.url.params.get_list("unit"))
                )
            else:
                route.respond(200, json=payload)
            routes[flow] = route
        yield routes


def scope_file(ingestor: Ingestor, geos: dict[str, list[str]]) -> None:
    ingestor._geos = geos


def slice_params(route: respx.Route) -> list[dict[str, list[str]]]:
    """Query params of slice downloads, excluding the freshness probes (single unit / coicop18)."""
    out = []
    for call in route.calls:
        items = call.request.url.params.multi_items()
        keys = {k for k, _ in items}
        single_unit = len([v for k, v in items if k == "unit"]) == 1
        if "coicop18" in keys or (single_unit and ("nace_r2" in keys or "cpa2_1" in keys)):
            continue
        out.append({k: [v for kk, v in items if kk == k] for k, _ in items})
    return out


async def rows(db, sql: str):
    _, records, _ = await db.run_readonly(sql, max_rows=5000)
    return records


@pytest.mark.asyncio
async def test_full_then_incremental_hicp_slice(mocked, test_db, tmp_path):
    ing = make(test_db, tmp_path)
    scope_file(ing, {"hicp_latest": ["EA"]})
    report = await ing.ingest("hicp", full=True, only_tables=("hicp_latest",))
    assert report.ok and report.rows == 18 and report.slices == 4  # one request per unit
    records = await rows(test_db, "SELECT unit, item, period, value, flag FROM hicp_latest")
    assert {r["item"] for r in records} == {"CP01", "FOOD", "TOTAL"}
    assert {r["unit"] for r in records} == {"RCH_A", "RCH_M"}  # I15/I25 slices were empty
    full_calls = slice_params(mocked["prc_hicp_minr"])
    assert len(full_calls) == 4 and all("sinceTimePeriod" not in c for c in full_calls)
    assert (await test_db.get_stamp("prc_hicp_minr")) == datetime.fromisoformat(
        "2026-12-17T11:00:00+01:00"
    )
    assert (Path(tmp_path) / "data" / "raw" / "prc_hicp_minr" / "EA_RCH_A.json.gz").exists()

    # Incremental: re-downloads from (latest − 15 months) and replaces that window only.
    report = await ing.ingest("hicp", full=False, only_tables=("hicp_latest",))
    assert report.ok and len(await rows(test_db, "SELECT 1 FROM hicp_latest")) == 18
    incr_calls = slice_params(mocked["prc_hicp_minr"])[4:]
    assert [c["unit"] for c in incr_calls] == [["RCH_A"], ["RCH_M"], ["I15"], ["I25"]]
    assert incr_calls[0]["sinceTimePeriod"] == ["2025-08"] and incr_calls[1]["sinceTimePeriod"] == ["2025-08"]
    assert all("sinceTimePeriod" not in c for c in incr_calls[2:])


@pytest.mark.asyncio
async def test_weights_and_labels(mocked, test_db, tmp_path):
    ing = make(test_db, tmp_path)
    scope_file(ing, {"hicp_weights": ["EA"]})
    report = await ing.ingest("hicp", full=True, only_tables=("hicp_weights",))
    assert report.ok
    records = await rows(test_db, "SELECT item, geo, year, weight FROM hicp_weights")
    assert records and max(r["year"] for r in records) == 2026
    labels = await test_db.read_labels()
    assert labels["coicop18"]["TOTAL"] == "Total"
    # Incremental on annual weights still works (no window, full replacement).
    assert (await ing.ingest("hicp", full=False, only_tables=("hicp_weights",))).ok
    assert len(await rows(test_db, "SELECT 1 FROM hicp_weights")) == len(records)


@pytest.mark.asyncio
async def test_ppi_markets_share_one_geo(mocked, test_db, tmp_path):
    ing = make(test_db, tmp_path)
    scope_file(ing, {"ppi": ["EA20"]})
    report = await ing.ingest("ppi", full=True)
    assert report.ok
    records = await rows(test_db, "SELECT market, indic, nace, unit FROM ppi")
    assert sorted({r["market"] for r in records}) == ["domestic", "non_domestic", "total"]
    assert {r["indic"] for r in records if r["market"] == "non_domestic"} == {
        "PRC_PRR_NDOM",
        "PRC_PRR_NDOM_EU",
    }
    # Second full refresh and an incremental pass never duplicate rows.
    await ing.ingest("ppi", full=True)
    await ing.ingest("ppi", full=False)
    assert len(await rows(test_db, "SELECT 1 FROM ppi")) == len(records)
    for flow in ("sts_inpp_m", "sts_inppd_m", "sts_inppnd_m"):
        assert slice_params(mocked[flow])[-1]["sinceTimePeriod"] == ["2025-07"]  # 2026-10 − 15m


@pytest.mark.asyncio
async def test_import_prices(mocked, test_db, tmp_path):
    ing = make(test_db, tmp_path)
    scope_file(ing, {"import_prices": ["EA20"]})
    report = await ing.ingest("import_prices", full=True)
    assert report.ok
    records = await rows(test_db, "SELECT indic, cpa FROM import_prices")
    assert {r["indic"] for r in records} == {"PRC_IMP", "PRC_IMP_EU"}


@pytest.mark.asyncio
async def test_empty_slice_never_wipes_existing_rows(mocked, test_db, tmp_path):
    ing = make(test_db, tmp_path)
    scope_file(ing, {"hicp_latest": ["EA"]})
    await ing.ingest("hicp", full=True, only_tables=("hicp_latest",))
    empty = {"id": ["freq", "unit", "coicop18", "geo", "time"], "size": [1, 0, 0, 0, 0], "value": {}, "dimension": {}}
    mocked["prc_hicp_minr"].side_effect = None
    mocked["prc_hicp_minr"].respond(200, json=empty)
    await ing.ingest("hicp", full=False, only_tables=("hicp_latest",))
    assert len(await rows(test_db, "SELECT 1 FROM hicp_latest")) == 18  # incremental keeps rows
    await ing.ingest("hicp", full=True, only_tables=("hicp_latest",))
    assert len(await rows(test_db, "SELECT 1 FROM hicp_latest")) == 0  # full refresh wipes


@pytest.mark.asyncio
async def test_discover_geos_and_stale_detection(mocked, test_db, tmp_path):
    ing = make(test_db, tmp_path)
    geos = await ing.discover_geos()
    assert geos["hicp_latest"] == ["EA"] and geos["ppi"] == ["EA20"]
    assert geos["import_prices"] == ["EA20"]
    assert (Path(tmp_path) / "data" / "scope.json").exists()
    stale = set(await ing.stale_flows("hicp"))
    assert stale == {"prc_hicp_iw", "prc_hicp_minr"}
    await test_db.set_stamp("prc_hicp_minr", datetime.fromisoformat("2026-12-17T11:00:00+01:00"))
    assert "prc_hicp_minr" not in await ing.stale_flows("hicp")
