"""Eurostat JSON-stat client/parser: real fixtures captured from the live API."""

import json
from pathlib import Path

import httpx
import pytest
import respx

from chat_inflation.config import EurostatConfig
from chat_inflation.eurostat import EurostatClient, JsonStatDataset

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def client() -> EurostatClient:
    return EurostatClient(
        EurostatConfig(
            base_url="https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data",
            calendar_ics_url="x",
            user_agent="test",
            timeout_s=5,
            pause_s=0,
        )
    )


def test_parse_expands_sparse_cube_in_dimension_order():
    payload = {
        "label": "tiny",
        "updated": "2026-12-17T11:00:00+01:00",
        "id": ["freq", "unit", "geo", "time"],
        "size": [1, 2, 2, 3],
        "value": {"0": 1.0, "1": 2.0, "4": 5.0, "11": 12.0},
        "status": {"1": "e"},
        "dimension": {
            "freq": {"category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
            "unit": {
                "category": {
                    "index": {"RCH_A": 0, "RCH_M": 1},
                    "label": {"RCH_A": "y/y", "RCH_M": "m/m"},
                }
            },
            "geo": {
                "category": {
                    "index": {"EA": 0, "DE": 1},
                    "label": {"EA": "Euro area", "DE": "Germany"},
                }
            },
            "time": {"category": {"index": {"2026-09": 0, "2026-10": 1, "2026-11": 2}}},
        },
    }
    data = JsonStatDataset.parse("tiny", payload)
    assert data.updated.year == 2026 and data.updated.utcoffset().total_seconds() == 3600
    frame = data.frame()
    # flat index = unit*6 + geo*3 + time; freq dropped
    assert frame.to_dicts() == [
        {"unit": "RCH_A", "geo": "EA", "time": "2026-09", "value": 1.0, "flag": ""},
        {"unit": "RCH_A", "geo": "EA", "time": "2026-10", "value": 2.0, "flag": "e"},
        {
            "unit": "RCH_A",
            "geo": "DE",
            "time": "2026-10",
            "value": 5.0,
            "flag": "",
        },  # index 4 = unit 0, geo 1, t 1
        {"unit": "RCH_M", "geo": "DE", "time": "2026-11", "value": 12.0, "flag": ""},  # index 11
    ]
    renamed = data.frame(
        rename={"coicop18": "x", "time": "period", "geo": "geo"}, drop_dims=("freq", "geo")
    )
    assert renamed.columns == ["unit", "period", "value", "flag"]


def test_minr_fixture():
    data = JsonStatDataset.parse("prc_hicp_minr", load("prc_hicp_minr_ea.json"))
    frame = data.frame(rename={"coicop18": "item", "time": "period"})
    assert frame.columns == ["unit", "item", "geo", "period", "value", "flag"]
    assert frame.height == 18
    row = frame.filter(
        frame["item"] == "TOTAL", frame["unit"] == "RCH_A", frame["period"] == "2026-11"
    )
    assert row["value"].to_list() == [3.7]  # EA headline flash-class value flagged 'e'
    assert set(frame["flag"].to_list()) <= {"", "e", "p"}
    assert data.labels["geo"]["EA"].startswith("Euro area")
    assert data.updated.month == 12


def test_fpd_fixture_has_release_dimension():
    frame = JsonStatDataset.parse("prc_hicp_fpd", load("prc_hicp_fpd_ea.json")).frame(
        rename={"coicop18": "item", "time": "period"}
    )
    assert set(frame["release"].to_list()) == {"FLS", "FIN"}
    nov = frame.filter(frame["item"] == "TOTAL", frame["period"] == "2026-11")
    assert sorted(nov["release"].to_list()) == ["FIN", "FLS"]
    assert set(nov["flag"].to_list()) == {"", "e"}


def test_weights_and_contributions_fixtures():
    weights = JsonStatDataset.parse("prc_hicp_iw", load("prc_hicp_iw_ea.json")).frame(
        rename={"coicop18": "item", "time": "year"}, drop_dims=("freq", "statinfo")
    )
    assert weights.columns == ["item", "geo", "year", "value", "flag"]
    assert weights.filter(weights["item"] == "TOTAL")["value"].unique().to_list() == [1000.0]
    contrib = JsonStatDataset.parse("prc_hicp_ctr", load("prc_hicp_ctr_ea.json")).frame(
        rename={"coicop18": "item", "time": "period"}, drop_dims=("freq", "unit")
    )
    assert contrib.columns == ["item", "geo", "period", "value", "flag"]
    assert contrib.height == 4


@pytest.mark.parametrize(
    ("name", "flow", "code_col", "rows"),
    [
        ("sts_inpp_m_ea20.json", "sts_inpp_m", "nace_r2", 8),
        ("sts_inppd_m_ea20.json", "sts_inppd_m", "nace_r2", 8),
        ("sts_inpi_m_ea20.json", "sts_inpi_m", "cpa2_1", 16),
    ],
)
def test_sts_fixtures(name, flow, code_col, rows):
    frame = JsonStatDataset.parse(flow, load(name)).frame(drop_dims=("freq", "indic_bt", "s_adj"))
    assert {"unit", "geo", "time", "value", "flag", code_col} <= set(frame.columns)
    assert frame.height == rows
    assert set(frame["unit"].to_list()) == {"PCH_SM", "I21"}


def test_build_params_repeats_multi_value_filters():
    params = EurostatClient.build_params(
        geo="EA", unit=["RCH_A", "RCH_M"], sinceTimePeriod="2026-01"
    )
    assert params == {
        "format": "JSON",
        "lang": "EN",
        "geo": "EA",
        "unit": ["RCH_A", "RCH_M"],
        "sinceTimePeriod": "2026-01",
    }


@pytest.mark.asyncio
async def test_fetch_retries_retryable_status_and_archives_raw():
    payload = (FIXTURES / "prc_hicp_minr_ea.json").read_bytes()
    archived: list[bytes] = []
    with respx.mock(
        base_url="https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"
    ) as mock:
        route = mock.get("/prc_hicp_minr").mock(
            side_effect=[httpx.Response(503), httpx.Response(200, content=payload)]
        )
        data = await client().fetch("prc_hicp_minr", geo="EA", raw_sink=archived.append, attempts=3)
        assert route.call_count == 2
    assert data.values and archived == [payload]
    assert route.calls.last.request.url.params["geo"] == "EA"
