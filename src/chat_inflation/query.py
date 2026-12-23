"""Read-only SQL over the PostgreSQL mirror: the ``/api/query`` endpoint and the agent's ``run_sql``.

The model writes DuckDB-flavoured SQL (the browser documentation is dialect-agnostic);
the guardrail validates it as a single read-only query and sqlglot transpiles it to the
PostgreSQL dialect before execution on the read-only pool.
"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

import sqlglot

from .config import AppConfig
from .db import Database
from .guardrail import GuardrailViolationError, validate_and_bound_sql

TABLE_DOCS: dict[str, str] = {
    "hicp_latest": "geo, unit, item, period, value, flag",
    "hicp_weights": "geo, item, year, weight, flag",
    "ppi": "geo, market, indic, nace, unit, period, value, flag",
    "import_prices": "geo, indic, cpa, unit, period, value, flag",
    "releases": "day, kind, title, at_utc",
    "labels": "dim, code, label",
}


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


def to_postgres(sql: str) -> str:
    """Transpile the guarded (DuckDB-dialect) statement to PostgreSQL; fall back on failure."""
    try:
        return sqlglot.transpile(sql, read="duckdb", write="postgres")[0]
    except sqlglot.errors.ParseError:
        return sql


class QueryService:
    def __init__(self, cfg: AppConfig, db: Database) -> None:
        self._cfg = cfg
        self._db = db

    def tables_description(self) -> dict[str, str]:
        return dict(TABLE_DOCS)

    async def execute(self, raw_sql: str) -> QueryResult:
        max_rows = self._cfg.query.max_rows
        try:
            sql = await asyncio.to_thread(validate_and_bound_sql, raw_sql, max_rows)
        except GuardrailViolationError as error:
            return QueryResult(sql=raw_sql[:2000], error=str(error))
        sql = await asyncio.to_thread(to_postgres, sql)
        started = time.perf_counter()
        try:
            columns, rows, truncated = await self._db.run_readonly(
                sql, max_rows=max_rows, timeout_s=self._cfg.query.timeout_s
            )
        except Exception as error:  # noqa: BLE001 — surfaced to the model as text
            message = str(error).splitlines()[0][:500]
            return QueryResult(
                sql=sql, error=message, elapsed_ms=int((time.perf_counter() - started) * 1000)
            )
        return QueryResult(
            sql=sql,
            columns=columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )
