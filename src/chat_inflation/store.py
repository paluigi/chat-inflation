"""Persistence: SQLite scheduler state, one parquet partition per geo per table, web bundle.

Parquet partitions (``data/bundle/tables/<table>/<geo>.parquet``) keep incremental
updates cheap: a refresh rewrites only the partitions it touched. DuckDB reads a
table with a glob. The browser bundle lives in ``data/bundle/web/`` and is rebuilt
from the server tables after every HICP ingest.
"""

import asyncio
import gzip
import hashlib
import json
import sqlite3
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import polars as pl

from .calendar import ReleaseEvent

HICP_TABLES = ("hicp_latest", "hicp_first_release", "hicp_weights", "hicp_contributions")
STI_TABLES = ("ppi", "import_prices")
ALL_TABLES = HICP_TABLES + STI_TABLES
WEB_HEADLINE_UNITS = ("RCH_A", "RCH_M")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS releases (
    uid TEXT PRIMARY KEY, day TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stamps (
    flow TEXT PRIMARY KEY, updated TEXT NOT NULL, checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ingest_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT,
    mode TEXT NOT NULL, grp TEXT NOT NULL, status TEXT NOT NULL, rows INTEGER, message TEXT
);
"""


class Store:
    def __init__(self, data_dir: Path) -> None:
        self.root = Path(data_dir)
        self.tables_dir = self.root / "bundle" / "tables"
        self.web_dir = self.root / "bundle" / "web"
        self.raw_dir = self.root / "raw"
        self.db_path = self.root / "state.db"
        for directory in (self.tables_dir, self.web_dir, self.raw_dir):
            directory.mkdir(parents=True, exist_ok=True)

    # --- SQLite state -----------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.executescript(_SCHEMA)
        return conn

    async def save_releases(self, events: list[ReleaseEvent]) -> None:
        def _write() -> None:
            with self._connect() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO releases(uid, day, kind, title, at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(e.uid, e.day.isoformat(), e.kind, e.title, e.at.isoformat()) for e in events],
                )

        await asyncio.to_thread(_write)

    async def releases(
        self, *, since: date | None = None, until: date | None = None
    ) -> list[ReleaseEvent]:
        def _read() -> list[tuple]:
            with self._connect() as conn:
                cur = conn.execute(
                    "SELECT day, kind, title, at FROM releases "
                    "WHERE (? IS NULL OR day >= ?) AND (? IS NULL OR day <= ?) ORDER BY day, title",
                    (since.isoformat() if since else None,) * 2
                    + (until.isoformat() if until else None,) * 2,
                )
                return cur.fetchall()

        rows = await asyncio.to_thread(_read)
        return [
            ReleaseEvent(day=date.fromisoformat(d), kind=k, title=t, at=datetime.fromisoformat(a))
            for d, k, t, a in rows
        ]

    async def get_stamp(self, flow: str) -> datetime | None:
        def _read() -> str | None:
            with self._connect() as conn:
                row = conn.execute("SELECT updated FROM stamps WHERE flow = ?", (flow,)).fetchone()
                return row[0] if row else None

        raw = await asyncio.to_thread(_read)
        return datetime.fromisoformat(raw) if raw else None

    async def set_stamp(self, flow: str, updated: datetime) -> None:
        def _write() -> None:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO stamps(flow, updated, checked_at) VALUES (?, ?, ?)",
                    (flow, updated.isoformat(), datetime.now(UTC).isoformat()),
                )

        await asyncio.to_thread(_write)

    async def start_run(self, mode: str, group: str) -> int:
        def _write() -> int:
            with self._connect() as conn:
                cur = conn.execute(
                    "INSERT INTO ingest_runs(started_at, mode, grp, status) "
                    "VALUES (?, ?, ?, 'running')",
                    (datetime.now(UTC).isoformat(), mode, group),
                )
                return int(cur.lastrowid)

        return await asyncio.to_thread(_write)

    async def finish_run(self, run_id: int, status: str, rows: int, message: str = "") -> None:
        def _write() -> None:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE ingest_runs SET finished_at = ?, status = ?, rows = ?, message = ? "
                    "WHERE id = ?",
                    (datetime.now(UTC).isoformat(), status, rows, message[:2000], run_id),
                )

        await asyncio.to_thread(_write)

    async def recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        def _read() -> list[dict[str, Any]]:
            with self._connect() as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM ingest_runs ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
                return [dict(r) for r in rows]

        return await asyncio.to_thread(_read)

    # --- Parquet partitions ---------------------------------------------------------

    def partition_path(self, table: str, geo: str) -> Path:
        return self.tables_dir / table / f"{geo}.parquet"

    def partition_geos(self, table: str) -> list[str]:
        directory = self.tables_dir / table
        if not directory.exists():
            return []
        return sorted(p.stem for p in directory.glob("*.parquet"))

    def read_partition(self, table: str, geo: str) -> pl.DataFrame | None:
        path = self.partition_path(table, geo)
        return pl.read_parquet(path) if path.exists() else None

    def write_partition(self, table: str, geo: str, frame: pl.DataFrame) -> None:
        path = self.partition_path(table, geo)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame = frame.sort(
            [
                c
                for c in ("unit", "item", "nace", "cpa", "indic", "market", "period", "year")
                if c in frame.columns
            ]
        )
        frame.write_parquet(path, compression="zstd", statistics=True)

    def drop_partition(self, table: str, geo: str) -> None:
        self.partition_path(table, geo).unlink(missing_ok=True)

    def scan_table(self, table: str) -> pl.LazyFrame:
        return pl.scan_parquet(self.tables_dir / table / "*.parquet")

    def read_table(self, table: str) -> pl.DataFrame:
        return self.scan_table(table).collect() if self.partition_geos(table) else pl.DataFrame()

    def table_summary(self, table: str, period_col: str = "period") -> dict[str, Any]:
        geos = self.partition_geos(table)
        if not geos:
            return {"rows": 0, "geos": 0, "min_period": None, "max_period": None}
        stats = (
            self.scan_table(table)
            .select(
                pl.len().alias("rows"),
                pl.col(period_col).min().alias("min_period"),
                pl.col(period_col).max().alias("max_period"),
            )
            .collect()
            .to_dicts()[0]
        )
        return {"rows": int(stats["rows"]), "geos": len(geos), **stats}

    # --- Raw archive ----------------------------------------------------------------------

    def archive_raw(self, flow: str, key: str, payload: bytes) -> Path:
        path = self.raw_dir / flow / f"{key}.json.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(payload, compresslevel=6))
        return path

    # --- Web bundle -----------------------------------------------------------------------

    def write_web_file(self, name: str, payload: bytes) -> dict[str, Any]:
        """Write an immutable, content-hashed bundle file and describe it for the manifest."""
        digest = hashlib.sha256(payload).hexdigest()[:10]
        stem, _, ext = name.partition(".")
        filename = f"{stem}.{digest}.{ext}"
        path = self.web_dir / filename
        path.write_bytes(payload)
        # Keep the previous generation for an hour so clients holding an older manifest still load.
        for old in self.web_dir.glob(f"{stem}.*.{ext}"):
            if old != path and time.time() - old.stat().st_mtime > 3600:
                old.unlink()
        return {"file": filename, "bytes": len(payload), "sha256": digest}

    def write_web_json(self, name: str, payload: Any) -> dict[str, Any]:
        return self.write_web_file(name, json.dumps(payload, ensure_ascii=False).encode())

    def write_manifest(self, manifest: dict[str, Any]) -> None:
        (self.web_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=1)
        )
