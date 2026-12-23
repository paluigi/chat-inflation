"""Ingest pipeline against mocked Eurostat responses (real fixtures) and a temp store."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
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
    "prc_hicp_fp": "prc_hicp_fp_ea.json",
    "prc_hicp_iw": "prc_hicp_iw_ea.json",
    "prc_hicp_ctr": "prc_hicp_ctr_ea.json",
    "sts_inpp_m": "sts_inpp_m_ea20.json",
    "sts_inppd_m": "sts_inppd_m_ea20.json",
    "sts_inpi_m": "sts_inpi_m_ea20.json",
}
PER_UNIT = {"prc_hicp_minr", "prc_hicp_fpd", "prc_hicp_fp"}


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


def scope_file(store: Store, geos: dict[str, list[str]]) -> None:
    (store.root / "scope.json").write_text(json.dumps(geos))


def read(store: Store, table: str, geo: str) -> pl.DataFrame:
    frame = store.read_partition(table, geo)
    assert frame is not None
    return frame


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


@pytest.mark.asyncio
async def test_full_then_incremental_hicp_slice(mocked, tmp_path):
    ing, store = make(tmp_path)
    scope_file(store, {"hicp_latest": ["EA"]})
    report = await ing.ingest("hicp", full=True, only_tables=("hicp_latest",))
    assert report.ok and report.rows == 18 and report.slices == 4  # one request per unit
    frame = read(store, "hicp_latest", "EA")
    assert frame.columns == ["unit", "item", "geo", "period", "value", "flag"]
    assert frame["item"].unique().sort().to_list() == ["CP01", "FOOD", "TOTAL"]
    assert set(frame["unit"].to_list()) == {"RCH_A", "RCH_M"}  # I15/I25 slices were empty
    full_calls = slice_params(mocked["prc_hicp_minr"])
    assert len(full_calls) == 4 and all("sinceTimePeriod" not in c for c in full_calls)
    assert (await store.get_stamp("prc_hicp_minr")) == datetime.fromisoformat(
        "2026-12-17T11:00:00+01:00"
    )
    assert (store.raw_dir / "prc_hicp_minr" / "EA_RCH_A.json.gz").exists()

    # Incremental: re-downloads from (latest − 15 months) and replaces that window only.
    report = await ing.ingest("hicp", full=False, only_tables=("hicp_latest",))
    assert report.ok and read(store, "hicp_latest", "EA").height == 18
    incr_calls = slice_params(mocked["prc_hicp_minr"])[4:]
    assert [c["unit"] for c in incr_calls] == [["RCH_A"], ["RCH_M"], ["I15"], ["I25"]]
    # units with stored rows are re-downloaded from (latest − 15 months); empty ones in full
    assert incr_calls[0]["sinceTimePeriod"] == ["2025-08"] and incr_calls[1]["sinceTimePeriod"] == [
        "2025-08"
    ]
    assert all("sinceTimePeriod" not in c for c in incr_calls[2:])


@pytest.mark.asyncio
async def test_first_release_weights_and_contributions(mocked, tmp_path):
    ing, store = make(tmp_path)
    scope_file(
        store, {"hicp_first_release": ["EA"], "hicp_weights": ["EA"], "hicp_contributions": ["EA"]}
    )
    report = await ing.ingest(
        "hicp", full=True, only_tables=("hicp_first_release", "hicp_weights", "hicp_contributions")
    )
    assert report.ok and report.slices == 7  # 4 units + 1 legacy flash, weights, contributions
    first = read(store, "hicp_first_release", "EA")
    assert first.columns == ["unit", "item", "release", "geo", "period", "value", "flag"]
    assert set(first["release"].to_list()) == {"FLS", "FIN"}
    assert first.height == 20  # 8 FPD rows + 12 legacy flash rows
    legacy = first.filter(
        pl.col("period") == "2025-12", pl.col("item") == "TOTAL", pl.col("unit") == "RCH_A"
    )
    assert legacy["release"].to_list() == ["FLS"]  # CP00 → TOTAL recode
    assert legacy["value"].to_list() == [2.0]
    assert "CP00" not in set(first["item"].to_list())
    weights = read(store, "hicp_weights", "EA")
    assert weights.columns == ["item", "geo", "year", "weight", "flag"]
    assert weights["year"].dtype == pl.Int32 and weights["year"].max() == 2026
    contrib = read(store, "hicp_contributions", "EA")
    assert contrib.columns == ["item", "geo", "period", "contribution", "flag"]
    assert ing.labels["coicop18"]["TOTAL"] == "Total"
    # Incremental on annual weights still works (no window, full replacement).
    assert (await ing.ingest("hicp", full=False, only_tables=("hicp_weights",))).ok
    assert read(store, "hicp_weights", "EA").height == weights.height
    # The frozen legacy slice is re-downloadable without a window and never duplicates rows.
    await ing.ingest("hicp", full=False, only_tables=("hicp_first_release",))
    assert read(store, "hicp_first_release", "EA").height == 20
    assert all("sinceTimePeriod" not in c for c in slice_params(mocked["prc_hicp_fp"]))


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
        assert slice_params(mocked[flow])[-1]["sinceTimePeriod"] == ["2025-07"]  # 2026-10 − 15m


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
    mocked["prc_hicp_minr"].side_effect = None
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
    )  # flash aggregates come from the FLS rows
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
    assert geos["hicp_latest"] == ["EA"] and geos["ppi"] == ["EA20"]
    assert geos["import_prices"] == ["EA20"]
    assert (store.root / "scope.json").exists()
    stale = set(await ing.stale_flows("hicp"))
    assert stale == {
        "prc_hicp_ctr",
        "prc_hicp_fpd",
        "prc_hicp_fp",
        "prc_hicp_iw",
        "prc_hicp_minr",
    }
    await store.set_stamp("prc_hicp_minr", datetime.fromisoformat("2026-12-17T11:00:00+01:00"))
    assert "prc_hicp_minr" not in await ing.stale_flows("hicp")
