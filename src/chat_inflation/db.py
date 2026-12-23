"""PostgreSQL storage: the single source of truth for data tables, labels and scheduler state.

Two connection pools: a read-write pool for the ingest and a read-only pool for queries
(`default_transaction_read_only = on` + per-statement `statement_timeout`). Data tables
are keyed so that an incremental refresh deletes exactly the rows a slice re-downloads
(one geo + one subset, optionally from a period cutoff) and bulk-copies the new ones.
"""

import json
import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import polars as pl
from psycopg_pool import AsyncConnectionPool

from .calendar import ReleaseEvent

logger = logging.getLogger(__name__)

DATA_TABLES = ("hicp_latest", "hicp_weights", "ppi", "import_prices")

TABLE_COLUMNS: dict[str, list[str]] = {
    "hicp_latest": ["geo", "unit", "item", "period", "value", "flag"],
    "hicp_weights": ["geo", "item", "year", "weight", "flag"],
    "ppi": ["geo", "market", "indic", "nace", "unit", "period", "value", "flag"],
    "import_prices": ["geo", "indic", "cpa", "unit", "period", "value", "flag"],
}
TABLE_PRIMARY_KEY: dict[str, list[str]] = {
    "hicp_latest": ["geo", "unit", "item", "period"],
    "hicp_weights": ["geo", "item", "year"],
    "ppi": ["geo", "market", "indic", "nace", "unit", "period"],
    "import_prices": ["geo", "indic", "cpa", "unit", "period"],
}
TABLE_INDEXES: dict[str, list[str]] = {
    "hicp_latest": ["(item, geo, period)", "(geo, unit, item, period)"],
    "hicp_weights": ["(item, geo, year)"],
    "ppi": ["(nace, market, geo, period)", "(geo, unit, period)"],
    "import_prices": ["(cpa, geo, period)", "(geo, unit, period)"],
}
VALUE_COLUMNS = {"hicp_latest": "value", "hicp_weights": "weight", "ppi": "value", "import_prices": "value"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS hicp_latest (
    geo TEXT NOT NULL, unit TEXT NOT NULL, item TEXT NOT NULL, period TEXT NOT NULL,
    value DOUBLE PRECISION, flag TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (geo, unit, item, period)
);
CREATE TABLE IF NOT EXISTS hicp_weights (
    geo TEXT NOT NULL, item TEXT NOT NULL, year INTEGER NOT NULL,
    weight DOUBLE PRECISION, flag TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (geo, item, year)
);
CREATE TABLE IF NOT EXISTS ppi (
    geo TEXT NOT NULL, market TEXT NOT NULL, indic TEXT NOT NULL, nace TEXT NOT NULL,
    unit TEXT NOT NULL, period TEXT NOT NULL, value DOUBLE PRECISION, flag TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (geo, market, indic, nace, unit, period)
);
CREATE TABLE IF NOT EXISTS import_prices (
    geo TEXT NOT NULL, indic TEXT NOT NULL, cpa TEXT NOT NULL, unit TEXT NOT NULL,
    period TEXT NOT NULL, value DOUBLE PRECISION, flag TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (geo, indic, cpa, unit, period)
);
CREATE TABLE IF NOT EXISTS labels (
    dim TEXT NOT NULL, code TEXT NOT NULL, label TEXT NOT NULL, PRIMARY KEY (dim, code)
);
CREATE TABLE IF NOT EXISTS releases (
    uid TEXT PRIMARY KEY, day TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stamps (
    flow TEXT PRIMARY KEY, updated TEXT NOT NULL, checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ingest_runs (
    id BIGSERIAL PRIMARY KEY, started_at TIMESTAMPTZ NOT NULL, finished_at TIMESTAMPTZ,
    mode TEXT NOT NULL, grp TEXT NOT NULL, status TEXT NOT NULL, rows INTEGER, message TEXT
);
CREATE INDEX IF NOT EXISTS hicp_latest_item_geo_period_idx ON hicp_latest (item, geo, period);
CREATE INDEX IF NOT EXISTS ppi_nace_geo_period_idx ON ppi (nace, market, geo, period);
CREATE INDEX IF NOT EXISTS import_prices_cpa_geo_period_idx ON import_prices (cpa, geo, period);
CREATE INDEX IF NOT EXISTS releases_day_idx ON releases (day);
"""


def _json_safe(value: Any) -> Any:
    """JSON cannot carry Decimal (numeric columns) — convert to float."""
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def _subset_sql(subset: dict[str, str], params: list[Any]) -> str:
    clauses = []
    for column, value in subset.items():
        params.append(value)
        clauses.append(f"{column} = %s")
    return " AND ".join(clauses)


class Database:
    def __init__(self, dsn: str, *, archive_dir: Path | None = None) -> None:
        self._dsn = dsn
        self._archive_dir = archive_dir
        self._rw: AsyncConnectionPool | None = None
        self._ro: AsyncConnectionPool | None = None

    # --- lifecycle ---------------------------------------------------------------------------

    async def open(self, *, min_size: int = 1, max_size: int = 8) -> None:
        if self._rw is not None:
            return
        self._rw = AsyncConnectionPool(self._dsn, min_size=min_size, max_size=max_size, open=False)
        self._ro = AsyncConnectionPool(
            self._dsn,
            min_size=1,
            max_size=4,
            kwargs={"options": "-c default_transaction_read_only=on"},
            open=False,
        )
        await self._rw.open()
        await self._ro.open()
        async with self._rw.connection() as conn:
            await conn.execute(_SCHEMA)

    async def truncate(self) -> None:
        """Empty all tables (test helper)."""
        async with self._pool().connection() as conn:
            for table in (
                "hicp_latest",
                "hicp_weights",
                "ppi",
                "import_prices",
                "labels",
                "releases",
                "stamps",
                "ingest_runs",
            ):
                await conn.execute(f"TRUNCATE {table} CASCADE")

    async def close(self) -> None:
        for pool in (self._rw, self._ro):
            if pool is not None:
                await pool.close()
        self._rw = self._ro = None

    def _pool(self, *, readonly: bool = False) -> AsyncConnectionPool:
        pool = self._ro if readonly else self._rw
        if pool is None:
            raise RuntimeError("Database not open.")
        return pool

    # --- read-only SQL -----------------------------------------------------------------------

    async def run_readonly(
        self, sql: str, params: tuple | None = None, *, max_rows: int = 5000, timeout_s: float = 30
    ) -> tuple[list[str], list[dict[str, Any]], bool]:
        """Run one statement on the read-only pool; returns (columns, rows, truncated)."""
        async with self._pool(readonly=True).connection() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL statement_timeout = {int(timeout_s * 1000)}")
                cursor = await conn.execute(sql, params)
                columns = [d.name for d in cursor.description] if cursor.description else []
                rows = await cursor.fetchmany(max_rows + 1)
        truncated = len(rows) > max_rows
        records = [dict(zip(columns, r, strict=True)) for r in rows[:max_rows]]
        return columns, [_json_safe(r) for r in records], truncated

    async def one(self, sql: str, params: tuple | None = None) -> Any:
        async with self._pool(readonly=True).connection() as conn:
            cursor = await conn.execute(sql, params)
            row = await cursor.fetchone()
            return row[0] if row else None

    async def row(self, sql: str, params: tuple | None = None) -> tuple | None:
        async with self._pool(readonly=True).connection() as conn:
            cursor = await conn.execute(sql, params)
            return await cursor.fetchone()

    # --- data tables --------------------------------------------------------------------------

    async def latest_period(
        self, table: str, geo: str, subset: dict[str, str], period_col: str = "period"
    ) -> str | None:
        params: list[Any] = [geo]
        where = _subset_sql(subset, params)
        sql = f"SELECT max({period_col}) FROM {table} WHERE geo = %s"
        if where:
            sql += f" AND {where}"
        return await self.one(sql, tuple(params))

    async def replace_subset(
        self,
        table: str,
        geo: str,
        subset: dict[str, str],
        frame: pl.DataFrame,
        *,
        cutoff: str | None = None,
        period_col: str = "period",
    ) -> int:
        """Delete the rows this slice covers (subset + optional period cutoff), insert the frame."""
        columns = TABLE_COLUMNS[table]
        params: list[Any] = [geo]
        where = "geo = %s"
        subset_where = _subset_sql(subset, params)
        if subset_where:
            where += f" AND {subset_where}"
        if cutoff:
            params.append(cutoff)
            where += f" AND {period_col} >= %s"
        inserted = 0
        async with self._pool().connection() as conn:
            async with conn.transaction():
                await conn.execute(f"DELETE FROM {table} WHERE {where}", tuple(params))
                if frame.height:
                    cursor = conn.cursor()
                    async with cursor.copy(
                        f"COPY {table} ({', '.join(columns)}) FROM STDIN"
                    ) as copy:
                        for row in frame.select(columns).iter_rows():
                            await copy.write_row(row)
                    inserted = frame.height
        return inserted

    async def table_summary(self, table: str, period_col: str = "period") -> dict[str, Any]:
        geos = await self.one(f"SELECT count(DISTINCT geo) FROM {table}")
        stats = await self.row(
            f"SELECT count(*), min({period_col})::text, max({period_col})::text FROM {table}"
        )
        rows, min_p, max_p = stats or (0, None, None)
        return {"rows": int(rows), "geos": int(geos), "min_period": min_p, "max_period": max_p}

    async def latest_periods(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        try:
            hicp = await self.one(
                "SELECT max(period) FROM hicp_latest "
                "WHERE item = 'TOTAL' AND unit = 'RCH_A' AND geo = 'EA'"
            )
            out["hicp"] = {"latest": hicp}
        except Exception:  # noqa: BLE001 — table may not exist yet
            out["hicp"] = None
        for table, col, code in (("ppi", "nace", "B-D"), ("import_prices", "cpa", "CPA_B-D")):
            try:
                out[table] = await self.one(
                    f"SELECT max(period) FROM {table} WHERE {col} = %s AND unit = 'PCH_SM' "
                    "AND geo IN ('EA21', 'EA20', 'EU27_2020')",
                    (code,),
                )
            except Exception:  # noqa: BLE001
                out[table] = None
        return out

    # --- labels ---------------------------------------------------------------------------------

    async def write_labels(self, labels: dict[str, dict[str, str]]) -> None:
        rows = [(dim, code, label) for dim, mapping in labels.items() for code, label in mapping.items()]
        async with self._pool().connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM labels WHERE dim = ANY(%s)", ([*labels.keys()],)
                )
                if rows:
                    cursor = conn.cursor()
                    async with cursor.copy("COPY labels (dim, code, label) FROM STDIN") as copy:
                        for row in rows:
                            await copy.write_row(row)

    async def read_labels(self) -> dict[str, dict[str, str]]:
        async with self._pool(readonly=True).connection() as conn:
            cursor = await conn.execute("SELECT dim, code, label FROM labels")
            rows = await cursor.fetchall()
        out: dict[str, dict[str, str]] = {}
        for dim, code, label in rows:
            out.setdefault(dim, {})[code] = label
        return out

    # --- scheduler state ------------------------------------------------------------------------

    async def save_releases(self, events: list[ReleaseEvent]) -> None:
        async with self._pool().connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM releases")
                if events:
                    cursor = conn.cursor()
                    async with cursor.copy(
                        "COPY releases (uid, day, kind, title, at_utc) FROM STDIN"
                    ) as copy:
                        for e in events:
                            await copy.write_row(
                                (e.uid, e.day.isoformat(), e.kind, e.title, e.at.isoformat())
                            )

    async def releases(self, *, since: date | None = None, until: date | None = None) -> list[dict[str, Any]]:
        _, rows, _ = await self.run_readonly(
            "SELECT day, kind, title, at_utc FROM releases "
            "WHERE (%s::text IS NULL OR day >= %s) AND (%s::text IS NULL OR day <= %s) "
            "ORDER BY day, title",
            (
                since.isoformat() if since else None,
                since.isoformat() if since else None,
                until.isoformat() if until else None,
                until.isoformat() if until else None,
            ),
            max_rows=5000,
        )
        return rows

    async def get_stamp(self, flow: str) -> datetime | None:
        raw = await self.one("SELECT updated FROM stamps WHERE flow = %s", (flow,))
        return datetime.fromisoformat(raw) if raw else None

    async def stamps(self) -> dict[str, str]:
        _, rows, _ = await self.run_readonly(
            "SELECT flow, updated FROM stamps", max_rows=100, timeout_s=10
        )
        return {r["flow"]: r["updated"] for r in rows}

    async def set_stamp(self, flow: str, updated: datetime) -> None:
        async with self._pool().connection() as conn:
            await conn.execute(
                "INSERT INTO stamps(flow, updated, checked_at) VALUES (%s, %s, %s) "
                "ON CONFLICT (flow) DO UPDATE SET updated = EXCLUDED.updated, "
                "checked_at = EXCLUDED.checked_at",
                (flow, updated.isoformat(), datetime.now(UTC).isoformat()),
            )

    async def start_run(self, mode: str, group: str) -> int:
        async with self._pool().connection() as conn:
            cursor = await conn.execute(
                "INSERT INTO ingest_runs(started_at, mode, grp, status) VALUES (%s, %s, %s, 'running') "
                "RETURNING id",
                (datetime.now(UTC), mode, group),
            )
            row = await cursor.fetchone()
            return int(row[0])

    async def finish_run(self, run_id: int, status: str, rows: int, message: str = "") -> None:
        async with self._pool().connection() as conn:
            await conn.execute(
                "UPDATE ingest_runs SET finished_at = %s, status = %s, rows = %s, message = %s "
                "WHERE id = %s",
                (datetime.now(UTC), status, rows, message[:2000], run_id),
            )

    async def recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        _, rows, _ = await self.run_readonly(
            "SELECT id, started_at::text AS started_at, finished_at::text AS finished_at, "
            "mode, grp, status, rows, message FROM ingest_runs ORDER BY id DESC LIMIT %s",
            (limit,),
            max_rows=limit,
        )
        return rows

    # --- misc ------------------------------------------------------------------------------------

    def archive_raw(self, flow: str, key: str, payload: bytes) -> None:
        if self._archive_dir is None:
            return
        path = self._archive_dir / flow / f"{key}.json.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(__import__("gzip").compress(payload, compresslevel=6))

    async def dump_state(self) -> dict[str, Any]:
        return {
            "tables": {
                t: await self.table_summary(t, "year" if t == "hicp_weights" else "period")
                for t in DATA_TABLES
            },
            "latest_periods": await self.latest_periods(),
        }


def _json(value: Any) -> str:  # kept for debugging helpers
    return json.dumps(value, ensure_ascii=False, default=str)
