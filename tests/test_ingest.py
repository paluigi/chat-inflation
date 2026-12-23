"""Ingest pipeline against mocked Eurostat responses (real fixtures) and a temp store."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import polars as pl
import pytest
import respx

from chat_inflation.calendar import ReleaseEvent
from chat_inflation.config import AppConfig
from chat_inflation.eurostat import EurostatClient
from chat_inflation.ingest import Ingestor
from chat_inflation.store import Store

BASE = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"
FIXTURES = Path(__file__).parent / "fixtures"
FLOWS = {
    "prc_hicp_minr": "prc_hicp_minr_ea.json",
    "prc_hicp_fpd": "prc_hicp_fpd_ea.json",
    "prc_hicp_iw": "prc_hicp_iw_ea.json",
    "prc_hicp_ctr": "prc_hicp_ctr_ea.json",
    "sts_inpp_m": "sts_inpp_m_ea20.json",
    "sts_inppd_m": "sts_inppd_m_ea20.json",
    "sts_inpi_m": "sts_inpi_m_ea20.json",
}


def make(tmp_path: Path) -> tuple[Ingestor, Store]:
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
                "first_release_units": ["RCH_A", "RCH_M", "I15", "I25"],
                "ppi_units": ["PCH_SM", "PCH_PRE", "I15", "I21"],
                "import_units": ["PCH_SM", "PCH_PRE", "I15", "I21"],
                "import_flow": "sts_inpi_m",
                "import_indicators": ["PRC_IMP", "PRC_IMP_EU"],
                "import_cpa": ["CPA_B-D", "CPA_C"],
                "ppi_nace": ["B-D", "C"],
                "ppi_markets": [
                    {"name": "total", "flow": "sts_inpp_m", "indicator": "PRC_PRR"},
                    {"name": "domestic", "flow": "sts_inppd_m", "indicator": "PRC_PRR_DOM"},
                ],
            },
            "ingest": {"lookback_months": 15, "archive_raw": True},
        }
    )
    store = Store(tmp_path / "data")
    return Ingestor(cfg, EurostatClient(cfg.eurostat), store), store


@pytest.fixture
async def mocked():
    with respx.mock(base_url=BASE, assert_all_called=False) as mock:
        routes = {flow: mock.get(f"/{flow}") for flow in FLOWS}
        for flow, route in routes.items():
            route.respond(200, json=json.loads((FIXTURES / FLOWS[flow]).read_text()))
        yield routes


def scope_file(store: Store, geos: dict[str, list[str]]) -> None:
    (store.root / "scope.json").write_text(json.dumps(geos))


def read(store: Store, table: str, geo: str) -> pl.DataFrame:
    frame = store.read_partition(table, geo)
    assert frame is not None
    return frame


def slice_params(route: respx.Route) -> list[dict[str, list[str]]]:
    """Query params of the slice downloads (the freshness probes use a single unit)."""
    out = []
    for call in route.calls:
        items = call.request.url.params.multi_items()
        if len([v for k, v in items if k == "unit"]) > 1:
            out.append({k: [v for kk, v in items if kk == k] for k, _ in items})
    return out


@pytest.mark.asyncio
async def test_full_then_incremental_hicp_slice(mocked, tmp_path):
    ing, store = make(tmp_path)
    scope_file(store, {"hicp_latest": ["EA"]})
    report = await ing.ingest("hicp", full=True, only_tables=("hicp_latest",))
    assert report.ok and report.rows == 18
    frame = read(store, "hicp_latest", "EA")
    assert frame.columns == ["unit", "item", "geo", "period", "value", "flag"]
    assert frame["item"].unique().sort().to_list() == ["CP01", "FOOD", "TOTAL"]
    assert "sinceTimePeriod" not in slice_params(mocked["prc_hicp_minr"])[0]
    assert (await store.get_stamp("prc_hicp_minr")) == datetime.fromisoformat(
        "2026-12-17T11:00:00+01:00"
    )
    assert (store.raw_dir / "prc_hicp_minr" / "EA.json.gz").exists()

    # Incremental: re-downloads from (latest − 15 months) and replaces that window only.
    report = await ing.ingest("hicp", full=False, only_tables=("hicp_latest",))
    assert report.ok and read(store, "hicp_latest", "EA").height == 18
    params = slice_params(mocked["prc_hicp_minr"])[-1]
    assert params["sinceTimePeriod"] == ["2025-08"] and params["unit"] == [
        "RCH_A",
        "RCH_M",
        "I15",
        "I25",
    ]


@pytest.mark.asyncio
async def test_first_release_weights_and_contributions(mocked, tmp_path):
    ing, store = make(tmp_path)
    scope_file(
        store, {"hicp_first_release": ["EA"], "hicp_weights": ["EA"], "hicp_contributions": ["EA"]}
    )
    report = await ing.ingest(
        "hicp", full=True, only_tables=("hicp_first_release", "hicp_weights", "hicp_contributions")
    )
    assert report.ok
    first = read(store, "hicp_first_release", "EA")
    assert first.columns == ["unit", "item", "release", "geo", "period", "value", "flag"]
    assert set(first["release"].to_list()) == {"FLS", "FIN"}
    weights = read(store, "hicp_weights", "EA")
    assert weights.columns == ["item", "geo", "year", "weight", "flag"]
    assert weights["year"].dtype == pl.Int32 and weights["year"].max() == 2026
    contrib = read(store, "hicp_contributions", "EA")
    assert contrib.columns == ["item", "geo", "period", "contribution", "flag"]
    assert ing.labels["coicop18"]["TOTAL"] == "Total"
    # Incremental on annual weights still works (no window, full replacement).
    assert (await ing.ingest("hicp", full=False, only_tables=("hicp_weights",))).ok
    assert read(store, "hicp_weights", "EA").height == weights.height


@pytest.mark.asyncio
async def test_ppi_markets_share_one_partition(mocked, tmp_path):
    ing, store = make(tmp_path)
    scope_file(store, {"ppi": ["EA20"]})
    report = await ing.ingest("ppi", full=True)
    assert report.ok and report.rows == 16
    frame = read(store, "ppi", "EA20")
    assert frame.columns == ["unit", "market", "nace", "geo", "period", "value", "flag"]
    assert sorted(frame["market"].unique().to_list()) == ["domestic", "total"]
    # A second full refresh replaces both market slices without duplicating rows.
    await ing.ingest("ppi", full=True)
    assert read(store, "ppi", "EA20").height == 16
    await ing.ingest("ppi", full=False)
    assert read(store, "ppi", "EA20").height == 16
    for flow in ("sts_inpp_m", "sts_inppd_m"):
        assert slice_params(mocked[flow])[-1]["sinceTimePeriod"] == [
            "2025-07"
        ]  # 2026-10 − 15 months


@pytest.mark.asyncio
async def test_import_prices(mocked, tmp_path):
    ing, store = make(tmp_path)
    scope_file(store, {"import_prices": ["EA20"]})
    report = await ing.ingest("import_prices", full=True)
    assert report.ok and report.rows == 16
    frame = read(store, "import_prices", "EA20")
    assert frame.columns == ["unit", "cpa", "indic", "geo", "period", "value", "flag"]
    assert set(frame["indic"].to_list()) == {"PRC_IMP", "PRC_IMP_EU"}


@pytest.mark.asyncio
async def test_empty_slice_never_wipes_existing_partition(mocked, tmp_path):
    ing, store = make(tmp_path)
    scope_file(store, {"hicp_latest": ["EA"]})
    await ing.ingest("hicp", full=True, only_tables=("hicp_latest",))
    empty = {
        "id": ["freq", "unit", "coicop18", "geo", "time"],
        "size": [1, 0, 0, 0, 0],
        "value": {},
        "dimension": {},
    }
    mocked["prc_hicp_minr"].respond(200, json=empty)
    await ing.ingest("hicp", full=False, only_tables=("hicp_latest",))
    assert read(store, "hicp_latest", "EA").height == 18
    await ing.ingest("hicp", full=True, only_tables=("hicp_latest",))
    assert not store.partition_path("hicp_latest", "EA").exists()


@pytest.mark.asyncio
async def test_web_bundle_and_manifest(mocked, tmp_path):
    ing, store = make(tmp_path)
    scope_file(
        store,
        {
            "hicp_latest": ["EA"],
            "hicp_first_release": ["EA"],
            "hicp_weights": ["EA"],
            "hicp_contributions": ["EA"],
        },
    )
    await ing.ingest("hicp", full=True)
    items = ing.headline_items()
    assert (
        "TOTAL" in items and "CP12" in items and "FOOD" in items
    )  # flash aggregate picked up from FLS rows
    events = [
        ReleaseEvent(
            day=date(2027, 1, 6),
            kind="hicp_flash",
            title="Flash estimate inflation euro area",
            at=datetime(2027, 1, 6, 10, tzinfo=UTC),
        )
    ]
    manifest = await ing.build_web_bundle(events)
    names = {k: v["file"] for k, v in manifest["files"].items()}
    assert set(names) == {
        "headline_latest",
        "headline_first_release",
        "weights",
        "contributions",
        "labels",
        "releases",
        "meta",
    }
    for filename in names.values():
        assert (store.web_dir / filename).exists()
    assert (store.web_dir / "manifest.json").exists()
    latest = pl.read_parquet(store.web_dir / names["headline_latest"])
    assert set(latest["unit"].to_list()) == {"RCH_A", "RCH_M"}
    labels = json.loads((store.web_dir / names["labels"]).read_text())
    assert labels["geo"]["EA"].startswith("Euro area") and labels["item"]["TOTAL"] == "Total"
    meta = json.loads((store.web_dir / names["meta"]).read_text())
    assert meta["latest_periods"]["hicp"]["latest"] == "2026-11"
    assert meta["next_releases"][0]["kind"] == "hicp_flash"
    assert meta["tables"]["hicp_latest"]["rows"] == 18


@pytest.mark.asyncio
async def test_discover_geos_and_stale_detection(mocked, tmp_path):
    ing, store = make(tmp_path)
    geos = await ing.discover_geos()
    assert (
        geos["hicp_latest"] == ["EA"]
        and geos["ppi"] == ["EA20"]
        and geos["import_prices"] == ["EA20"]
    )
    assert (store.root / "scope.json").exists()
    assert set(await ing.stale_flows("hicp")) == {
        "prc_hicp_ctr",
        "prc_hicp_fpd",
        "prc_hicp_iw",
        "prc_hicp_minr",
    }
    await store.set_stamp("prc_hicp_minr", datetime.fromisoformat("2026-12-17T11:00:00+01:00"))
    assert "prc_hicp_minr" not in await ing.stale_flows("hicp")
