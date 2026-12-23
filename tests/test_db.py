"""PostgreSQL storage layer: schema, subset replacement, labels, scheduler state."""

import polars as pl
import pytest

from chat_inflation.db import Database


@pytest.mark.asyncio
async def test_replace_subset_insert_and_delete(test_db: Database):
    frame = pl.DataFrame(
        {
            "geo": ["EA"] * 3,
            "unit": ["RCH_A"] * 3,
            "item": ["TOTAL"] * 3,
            "period": ["2026-09", "2026-10", "2026-11"],
            "value": [3.8, 4.0, 3.7],
            "flag": ["", "", "e"],
        }
    )
    await test_db.replace_subset("hicp_latest", "EA", {}, frame)
    cols, rows, truncated = await test_db.run_readonly(
        "SELECT period, value FROM hicp_latest ORDER BY period"
    )
    assert [r["period"] for r in rows] == ["2026-09", "2026-10", "2026-11"]
    assert not truncated

    # A full replacement of one unit subset removes only that unit's rows.
    other = pl.DataFrame(
        {
            "geo": ["DE"],
            "unit": ["RCH_M"],
            "item": ["TOTAL"],
            "period": ["2026-11"],
            "value": [0.4],
            "flag": [""],
        }
    )
    await test_db.replace_subset("hicp_latest", "DE", {}, other)
    empty = pl.DataFrame(
        schema={
            "geo": pl.String,
            "unit": pl.String,
            "item": pl.String,
            "period": pl.String,
            "value": pl.Float64,
            "flag": pl.String,
        }
    )
    await test_db.replace_subset("hicp_latest", "EA", {"unit": "RCH_A"}, empty)
    n = await test_db.one("SELECT count(*) FROM hicp_latest")
    assert n == 1  # DE row survived, EA/RCH_A rows deleted


@pytest.mark.asyncio
async def test_replace_subset_cutoff_keeps_old_rows(test_db: Database):
    seed = pl.DataFrame(
        {
            "geo": ["EA"] * 3,
            "unit": ["RCH_A"] * 3,
            "item": ["TOTAL"] * 3,
            "period": ["2026-09", "2026-10", "2026-11"],
            "value": [3.8, 4.0, 3.7],
            "flag": ["", "", ""],
        }
    )
    await test_db.replace_subset("hicp_latest", "EA", {}, seed)
    new_window = pl.DataFrame(
        {
            "geo": ["EA", "EA"],
            "unit": ["RCH_A", "RCH_A"],
            "item": ["TOTAL", "TOTAL"],
            "period": ["2026-10", "2026-11"],
            "value": [4.1, 3.9],
            "flag": ["", ""],
        }
    )
    await test_db.replace_subset("hicp_latest", "EA", {}, new_window, cutoff="2026-10")
    cols, rows, _ = await test_db.run_readonly("SELECT period, value FROM hicp_latest ORDER BY period")
    assert [(r["period"], r["value"]) for r in rows] == [
        ("2026-09", 3.8),  # old row untouched
        ("2026-10", 4.1),
        ("2026-11", 3.9),
    ]
    assert await test_db.latest_period("hicp_latest", "EA", {}) == "2026-11"
    assert await test_db.latest_period("hicp_latest", "XX", {}) is None


@pytest.mark.asyncio
async def test_readonly_pool_rejects_writes(test_db: Database):
    import psycopg

    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        await test_db.run_readonly("INSERT INTO stamps(flow, updated, checked_at) VALUES ('x', 'y', 'z')")


@pytest.mark.asyncio
async def test_labels_roundtrip(test_db: Database):
    await test_db.write_labels({"geo": {"EA": "Euro area"}, "item": {"TOTAL": "Total", "CP01": "Food"}})
    await test_db.write_labels({"geo": {"DE": "Germany"}})  # replaces only dim geo
    labels = await test_db.read_labels()
    assert labels["geo"] == {"DE": "Germany"}
    assert labels["item"]["TOTAL"] == "Total"


@pytest.mark.asyncio
async def test_scheduler_state(test_db: Database):
    from datetime import UTC, date, datetime

    from chat_inflation.calendar import ReleaseEvent

    events = [
        ReleaseEvent(
            day=date(2027, 1, 6), kind="hicp_flash", title="Flash", at=datetime(2027, 1, 6, 10, tzinfo=UTC)
        )
    ]
    await test_db.save_releases(events)
    rows = await test_db.releases()
    assert rows[0]["kind"] == "hicp_flash" and rows[0]["at_utc"] == "2027-01-06T10:00:00+00:00"

    run_id = await test_db.start_run("full", "hicp")
    await test_db.finish_run(run_id, "ok", 123, "")
    runs = await test_db.recent_runs(5)
    assert runs[0]["status"] == "ok" and runs[0]["rows"] == 123

    await test_db.set_stamp("prc_hicp_minr", datetime.fromisoformat("2026-12-17T11:00:00+01:00"))
    assert (await test_db.get_stamp("prc_hicp_minr")) == datetime.fromisoformat("2026-12-17T11:00:00+01:00")
    assert "prc_hicp_minr" in await test_db.stamps()


@pytest.mark.asyncio
async def test_table_summary_and_latest_periods(test_db: Database):
    frame = pl.DataFrame(
        {
            "geo": ["EA", "DE"],
            "unit": ["RCH_A", "RCH_A"],
            "item": ["TOTAL", "TOTAL"],
            "period": ["2026-11", "2026-10"],
            "value": [3.7, 2.7],
            "flag": ["", ""],
        }
    )
    await test_db.replace_subset("hicp_latest", "EA", {}, frame.filter(pl.col("geo") == "EA"))
    await test_db.replace_subset("hicp_latest", "DE", {}, frame.filter(pl.col("geo") == "DE"))
    summary = await test_db.table_summary("hicp_latest")
    assert summary["rows"] == 2 and summary["geos"] == 2 and summary["max_period"] == "2026-11"
    latest = await test_db.latest_periods()
    assert latest["hicp"]["latest"] == "2026-11"
