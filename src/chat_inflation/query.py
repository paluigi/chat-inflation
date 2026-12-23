"""Server-side read-only SQL over the full parquet mirror (DuckDB): the ``/api/query`` endpoint."""

import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import duckdb

from .config import AppConfig
from .guardrail import GuardrailViolationError, validate_and_bound_sql
from .store import ALL_TABLES, Store

logger = logging.getLogger(__name__)

LABEL_TABLES = {
    "geo_labels": ("geo", "geo"),
    "item_labels": ("coicop18", "item"),
    "unit_labels": ("unit", "unit"),
    "nace_labels": ("nace_r2", "nace"),
    "cpa_labels": ("cpa2_1", "cpa"),
}

# Column types used to create empty typed views before the first ingest lands.
TABLE_SCHEMAS: dict[str, list[tuple[str, str]]] = {
    "hicp_latest": [
        ("unit", "VARCHAR"),
        ("item", "VARCHAR"),
        ("geo", "VARCHAR"),
        ("period", "VARCHAR"),
        ("value", "DOUBLE"),
        ("flag", "VARCHAR"),
    ],
    "hicp_first_release": [
        ("unit", "VARCHAR"),
        ("item", "VARCHAR"),
        ("release", "VARCHAR"),
        ("geo", "VARCHAR"),
        ("period", "VARCHAR"),
        ("value", "DOUBLE"),
        ("flag", "VARCHAR"),
    ],
    "hicp_weights": [
        ("item", "VARCHAR"),
        ("geo", "VARCHAR"),
        ("year", "INTEGER"),
        ("weight", "DOUBLE"),
        ("flag", "VARCHAR"),
    ],
    "hicp_contributions": [
        ("item", "VARCHAR"),
        ("geo", "VARCHAR"),
        ("period", "VARCHAR"),
        ("contribution", "DOUBLE"),
        ("flag", "VARCHAR"),
    ],
    "ppi": [
        ("unit", "VARCHAR"),
        ("market", "VARCHAR"),
        ("nace", "VARCHAR"),
        ("geo", "VARCHAR"),
        ("period", "VARCHAR"),
        ("value", "DOUBLE"),
        ("flag", "VARCHAR"),
    ],
    "import_prices": [
        ("unit", "VARCHAR"),
        ("cpa", "VARCHAR"),
        ("indic", "VARCHAR"),
        ("geo", "VARCHAR"),
        ("period", "VARCHAR"),
        ("value", "DOUBLE"),
        ("flag", "VARCHAR"),
    ],
    "releases": [
        ("day", "VARCHAR"),
        ("kind", "VARCHAR"),
        ("title", "VARCHAR"),
        ("at_utc", "VARCHAR"),
    ],
}


def _empty_view_sql(table: str) -> str:
    columns = ", ".join(f"CAST(NULL AS {dtype}) AS {name}" for name, dtype in TABLE_SCHEMAS[table])
    return f"CREATE OR REPLACE VIEW {table} AS SELECT {columns} WHERE false;"


@dataclass
class QueryResult:
    sql: str
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    error: str | None = None
    elapsed_ms: int = 0

    def to_json(self) -> dict[str, Any]:
        payload = {
            "sql": self.sql,
            "columns": self.columns,
            "rows": self.rows,
            "row_count": self.row_count,
            "truncated": self.truncated,
            "elapsed_ms": self.elapsed_ms,
        }
        if self.error:
            payload["error"] = self.error
        return payload


class QueryService:
    """One DuckDB connection guarded by a lock; each query gets a watchdog interrupt."""

    def __init__(self, cfg: AppConfig, store: Store) -> None:
        self._cfg = cfg
        self._store = store
        self._lock = threading.RLock()  # open() calls refresh() while holding the lock
        self._conn: duckdb.DuckDBPyConnection | None = None
        self._releases: list[dict[str, Any]] = []

    def _views_sql(self) -> str:
        statements = []
        for table in ALL_TABLES:
            directory = self._store.tables_dir / table
            if self._store.partition_geos(table):
                pattern = (directory / "*.parquet").as_posix()
                statements.append(
                    f"CREATE OR REPLACE VIEW {table} AS SELECT * FROM read_parquet('{pattern}');"
                )
            else:
                statements.append(_empty_view_sql(table))
        return "\n".join(statements)

    def open(self) -> None:
        with self._lock:
            self._conn = duckdb.connect(database=":memory:")
            self._conn.execute("SET threads TO 2;")
            self.refresh()

    def refresh(self) -> None:
        """(Re)create views and label tables — call after an ingest."""
        if self._conn is None:
            return
        with self._lock:
            for table in ALL_TABLES:
                directory = self._store.tables_dir / table
                directory.mkdir(parents=True, exist_ok=True)
            self._conn.execute(self._views_sql())
            labels = (
                json.loads((self._store.root / "labels.json").read_text())
                if (self._store.root / "labels.json").exists()
                else {}
            )
            for table, (dim, col) in LABEL_TABLES.items():
                pairs = sorted(labels.get(dim, {}).items())
                self._conn.execute(f"DROP TABLE IF EXISTS {table}")
                self._conn.execute(f"CREATE TABLE {table}({col} VARCHAR, label VARCHAR)")
                if pairs:
                    self._conn.executemany(f"INSERT INTO {table} VALUES (?, ?)", pairs)

    def set_releases(self, releases: list[dict[str, Any]]) -> None:
        self._releases = releases
        if self._conn is None:
            return
        with self._lock:
            self._conn.execute("DROP TABLE IF EXISTS releases")
            self._conn.execute(
                "CREATE TABLE releases(day VARCHAR, kind VARCHAR, title VARCHAR, at_utc VARCHAR)"
            )
            rows = [(r["day"], r["kind"], r["title"], r["at"]) for r in releases]
            if rows:
                self._conn.executemany("INSERT INTO releases VALUES (?, ?, ?, ?)", rows)

    def tables_description(self) -> dict[str, str]:
        if self._conn is None:
            return {}
        out: dict[str, str] = {}
        with self._lock:
            for table in (*ALL_TABLES, *LABEL_TABLES, "releases"):
                try:
                    cols = self._conn.execute(f"DESCRIBE {table}").fetchall()
                except Exception:  # noqa: BLE001
                    continue
                out[table] = ", ".join(f"{c[0]} {c[1]}" for c in cols)
        return out

    async def execute(self, raw_sql: str) -> QueryResult:
        max_rows = self._cfg.query.max_rows
        try:
            sql = await asyncio.to_thread(validate_and_bound_sql, raw_sql, max_rows)
        except GuardrailViolationError as error:
            return QueryResult(sql=raw_sql[:2000], error=str(error))
        if self._conn is None:
            return QueryResult(sql=sql, error="Query engine not ready (data still loading).")
        return await asyncio.to_thread(self._run, sql, max_rows)

    def _run(self, sql: str, max_rows: int) -> QueryResult:
        started = time.perf_counter()
        with self._lock:
            assert self._conn is not None
            conn = self._conn.cursor()
            timer = threading.Timer(self._cfg.query.timeout_s, conn.interrupt)
            timer.start()
            try:
                cursor = conn.execute(sql)
                columns = [d[0] for d in cursor.description] if cursor.description else []
                rows = cursor.fetchmany(max_rows + 1)
            except Exception as error:  # noqa: BLE001 — surfaced to the model as text
                message = str(error).splitlines()[0][:500]
                return QueryResult(
                    sql=sql, error=message, elapsed_ms=int((time.perf_counter() - started) * 1000)
                )
            finally:
                timer.cancel()
                conn.close()
        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
        records = [dict(zip(columns, r, strict=True)) for r in rows]
        return QueryResult(
            sql=sql,
            columns=columns,
            rows=records,
            row_count=len(records),
            truncated=truncated,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )
