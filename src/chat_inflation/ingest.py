"""Ingest: Eurostat slices → PostgreSQL, geo discovery, freshness checks.

One table per dataset, keyed so an incremental refresh deletes exactly the rows a
slice re-downloads (one geo + one subset, optionally from a period cutoff) and
bulk-copies the new ones. A full refresh re-downloads every slice; an incremental
one re-downloads from (latest stored period − ``lookback_months``) so revisions of
recent months are picked up. Raw JSON-stat payloads are archived gzipped.
"""

import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import polars as pl

from .config import AppConfig
from .db import Database
from .eurostat import EurostatClient, JsonStatDataset

logger = logging.getLogger(__name__)

GROUPS: dict[str, tuple[str, ...]] = {
    "hicp": ("hicp_latest", "hicp_weights"),
    "ppi": ("ppi",),
    "import_prices": ("import_prices",),
}
ALL_TABLES = ("hicp_latest", "hicp_weights", "ppi", "import_prices")
GROUPS["all"] = ALL_TABLES
HICP_GROUP_FOR_KIND = {
    "hicp_flash": "hicp",
    "hicp_final": "hicp",
    "ppi": "ppi",
    "import_prices": "import_prices",
}
RENAME_HICP = {"coicop18": "item", "time": "period"}
RENAME_WEIGHTS = {"coicop18": "item", "time": "year"}
RENAME_PPI = {"nace_r2": "nace", "indic_bt": "indic", "time": "period"}
RENAME_IMPORT = {"cpa2_1": "cpa", "indic_bt": "indic", "time": "period"}


@dataclass
class IngestReport:
    group: str
    mode: str
    rows: int = 0
    slices: int = 0
    errors: list[str] = field(default_factory=list)
    updated: dict[str, str] = field(default_factory=dict)
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None

    def finish(self) -> "IngestReport":
        self.finished_at = datetime.now(UTC)
        return self

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True)
class SliceSpec:
    table: str
    flow: str
    filters: dict[str, Any]
    renames: dict[str, str]
    drop: tuple[str, ...]
    extra: dict[str, str]
    period_col: str
    value_col: str
    archive_key: str
    # Rows this slice replaces (constant column values, e.g. unit / market).
    subset: dict[str, str] = field(default_factory=dict)

    def split_by_unit(self) -> list["SliceSpec"]:
        """Fallback after an HTTP 413: one sub-slice per unit, each replacing its own rows."""
        units = self.filters.get("unit")
        if not isinstance(units, list) or len(units) < 2 or "unit" in self.subset:
            return [self]
        out = []
        for unit in units:
            out.append(
                replace(
                    self,
                    filters={**self.filters, "unit": unit},
                    archive_key=f"{self.archive_key}_{unit}",
                    subset={**self.subset, "unit": unit},
                )
            )
        return out


class Ingestor:
    def __init__(self, cfg: AppConfig, client: EurostatClient, db: Database, data_dir: Path) -> None:
        self._cfg = cfg
        self._client = client
        self._db = db
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._labels: dict[str, dict[str, str]] = defaultdict(dict)
        self._labels_loaded = False
        self._geos: dict[str, list[str]] = {}

    # --- Scope discovery ------------------------------------------------------------

    @property
    def geos(self) -> dict[str, list[str]]:
        return self._geos

    def _excluded(self) -> set[str]:
        return set(self._cfg.scope.exclude_geos)

    async def discover_geos(self) -> dict[str, list[str]]:
        """Ask Eurostat which geos carry data for each table (recent window), minus exclusions."""
        scope = self._cfg.scope
        since = (datetime.now(UTC) - timedelta(days=400)).strftime("%Y-%m")
        excluded = self._excluded()

        async def geos_of(flow: str, **filters: Any) -> list[str]:
            data = await self._client.fetch(flow, sinceTimePeriod=since, **filters)
            self._absorb_labels(data)
            return sorted(set(data.categories.get("geo", [])) - excluded)

        result: dict[str, list[str]] = {}
        result["hicp_latest"] = await geos_of("prc_hicp_minr", coicop18="TOTAL", unit="RCH_A")
        result["hicp_weights"] = await geos_of("prc_hicp_iw", coicop18="TOTAL", statinfo="IW")
        ppi_geos: set[str] = set()
        for market in scope.ppi_markets:
            ppi_geos |= set(
                await geos_of(
                    market.flow,
                    nace_r2="B-D",
                    s_adj="NSA",
                    indic_bt=market.indicators[0],
                    unit="PCH_SM",
                )
            )
        result["ppi"] = sorted(ppi_geos)
        result["import_prices"] = await geos_of(
            scope.import_flow, cpa2_1="CPA_B-D", s_adj="NSA", indic_bt="PRC_IMP", unit="PCH_SM"
        )
        self._geos = result
        (self._data_dir / "scope.json").write_text(json.dumps(result, indent=1))
        return result

    def load_geos(self) -> dict[str, list[str]]:
        if not self._geos:
            path = self._data_dir / "scope.json"
            self._geos = json.loads(path.read_text()) if path.exists() else {}
        return self._geos

    # --- Slice specs ----------------------------------------------------------------------

    def slice_specs(self, table: str, geo: str) -> list[SliceSpec]:
        """Download slices for one geo. HICP is split per unit: Eurostat answers 413 above ~5 MB."""
        scope = self._cfg.scope
        if table == "hicp_latest":
            return [
                SliceSpec(
                    table,
                    "prc_hicp_minr",
                    {"geo": geo, "unit": unit},
                    RENAME_HICP,
                    ("freq",),
                    {},
                    "period",
                    "value",
                    f"{geo}_{unit}",
                    {"unit": unit},
                )
                for unit in scope.hicp_units
            ]
        if table == "hicp_weights":
            return [
                SliceSpec(
                    table,
                    "prc_hicp_iw",
                    {"geo": geo, "statinfo": "IW"},
                    RENAME_WEIGHTS,
                    ("freq", "statinfo"),
                    {},
                    "year",
                    "weight",
                    geo,
                )
            ]
        if table == "ppi":
            return [
                SliceSpec(
                    table,
                    m.flow,
                    {
                        "geo": geo,
                        "indic_bt": m.indicators,
                        "s_adj": "NSA",
                        "nace_r2": scope.ppi_nace,
                        "unit": scope.ppi_units,
                    },
                    RENAME_PPI,
                    ("freq", "s_adj"),
                    {"market": m.name},
                    "period",
                    "value",
                    f"{m.name}_{geo}",
                    {"market": m.name},
                )
                for m in scope.ppi_markets
            ]
        if table == "import_prices":
            return [
                SliceSpec(
                    table,
                    scope.import_flow,
                    {
                        "geo": geo,
                        "indic_bt": scope.import_indicators,
                        "s_adj": "NSA",
                        "cpa2_1": scope.import_cpa,
                        "unit": scope.import_units,
                    },
                    RENAME_IMPORT,
                    ("freq", "s_adj"),
                    {},
                    "period",
                    "value",
                    geo,
                )
            ]
        raise ValueError(table)

    PROBES: dict[str, dict[str, Any]] = {
        "prc_hicp_minr": {
            "geo": "EA",
            "coicop18": "TOTAL",
            "unit": "RCH_A",
            "sinceTimePeriod": "2020-01",
        },
        "prc_hicp_iw": {
            "geo": "EA",
            "coicop18": "TOTAL",
            "statinfo": "IW",
            "sinceTimePeriod": "2020",
        },
    }

    def flows_for_group(self, group: str) -> list[str]:
        flows: list[str] = []
        for table in GROUPS[group]:
            flows.extend(spec.flow for spec in self.slice_specs(table, "EA"))
        return sorted(set(flows))

    def probe_for(self, flow: str) -> dict[str, Any]:
        if flow in self.PROBES:
            return dict(self.PROBES[flow])
        scope = self._cfg.scope
        if flow == scope.import_flow:
            return {
                "geo": "EA20",
                "cpa2_1": "CPA_B-D",
                "s_adj": "NSA",
                "indic_bt": "PRC_IMP",
                "unit": "PCH_SM",
                "sinceTimePeriod": "2020-01",
            }
        for market in scope.ppi_markets:
            if market.flow == flow:
                return {
                    "geo": "EA20",
                    "nace_r2": "B-D",
                    "s_adj": "NSA",
                    "indic_bt": market.indicators[0],
                    "unit": "PCH_SM",
                    "sinceTimePeriod": "2020-01",
                }
        return {}

    # --- Freshness ------------------------------------------------------------------------

    async def updated_stamps(self, group: str = "all") -> dict[str, datetime | None]:
        stamps: dict[str, datetime | None] = {}
        for flow in self.flows_for_group(group):
            try:
                stamps[flow] = await self._client.fetch_updated(flow, self.probe_for(flow))
            except Exception as error:  # noqa: BLE001 — a probe failure must not stop the others
                logger.warning("updated probe failed for %s: %s", flow, error)
                stamps[flow] = None
        return stamps

    async def stale_flows(self, group: str = "all") -> list[str]:
        """Flows whose Eurostat ``updated`` is newer than the last successful ingest."""
        stale = []
        for flow, updated in (await self.updated_stamps(group)).items():
            if updated is None:
                continue
            known = await self._db.get_stamp(flow)
            if known is None or updated > known:
                stale.append(flow)
        return stale

    # --- Ingest -----------------------------------------------------------------------------

    async def ingest(
        self, group: str, *, full: bool, only_tables: tuple[str, ...] | None = None
    ) -> IngestReport:
        mode = "full" if full else "incremental"
        report = IngestReport(group=group, mode=mode)
        geos = self.load_geos() or await self.discover_geos()
        tables = [t for t in GROUPS[group] if only_tables is None or t in only_tables]
        for table in tables:
            for geo in geos.get(table, []):
                for spec in self.slice_specs(table, geo):
                    try:
                        rows = await self._ingest_slice(spec, full=full, report=report)
                        report.rows += rows
                        report.slices += 1
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code != 413:
                            logger.exception("slice failed: %s/%s", spec.flow, geo)
                            report.errors.append(f"{spec.table}/{geo}: {error}")
                            continue
                        # Eurostat caps response size: retry the slice one unit at a time.
                        for sub in spec.split_by_unit():
                            try:
                                report.rows += await self._ingest_slice(
                                    sub, full=full, report=report
                                )
                                report.slices += 1
                            except Exception as inner:  # noqa: BLE001
                                logger.exception("slice failed: %s/%s", sub.flow, geo)
                                report.errors.append(f"{sub.table}/{geo}: {inner}")
                    except Exception as error:  # noqa: BLE001 — log and keep going
                        logger.exception("slice failed: %s/%s", spec.flow, geo)
                        report.errors.append(f"{spec.table}/{geo}: {error}")
        await self.persist_labels()
        stamps = await self.updated_stamps(group)
        for flow, updated in stamps.items():
            if updated is not None:
                await self._db.set_stamp(flow, updated)
                report.updated[flow] = updated.isoformat()
        return report.finish()

    async def _ingest_slice(self, spec: SliceSpec, *, full: bool, report: IngestReport) -> int:
        geo = spec.filters["geo"]
        filters = dict(spec.filters)
        # Incremental: re-download from (latest stored period − lookback) and replace those rows.
        cutoff: str | None = None
        if not full and spec.period_col == "period":
            latest = await self._db.latest_period(spec.table, geo, spec.subset)
            if latest:
                cutoff = (
                    pl.select(
                        pl.lit(latest)
                        .str.to_date("%Y-%m")
                        .dt.offset_by(f"-{self._cfg.ingest.lookback_months}mo")
                        .dt.strftime("%Y-%m")
                    ).item()
                )
                filters["sinceTimePeriod"] = cutoff
        raw_sink = (
            (lambda payload, s=spec: self._archive(s, payload))
            if self._cfg.ingest.archive_raw
            else None
        )
        data = await self._client.fetch(spec.flow, raw_sink=raw_sink, **filters)
        self._absorb_labels(data)
        frame = data.frame(rename=spec.renames, drop_dims=spec.drop)
        if spec.value_col != "value":
            frame = frame.rename({"value": spec.value_col})
        for column, value in spec.extra.items():
            frame = frame.with_columns(pl.lit(value).alias(column))
        frame = self._harmonize(frame, spec)

        if frame.height == 0:
            # Nothing published for this slice. Full refresh: the subset disappears (the
            # delete in replace_subset still runs). Incremental: never wipe data because
            # of one empty answer — do nothing.
            if full:
                await self._db.replace_subset(spec.table, geo, spec.subset, frame)
            logger.info("%s %s: empty slice (%s)", spec.table, geo, "full" if full else "kept")
            return 0

        await self._db.replace_subset(spec.table, geo, spec.subset, frame, cutoff=cutoff)
        logger.info(
            "%s %s: %d rows (cutoff=%s)", spec.table, spec.archive_key, frame.height, cutoff
        )
        return frame.height

    def _harmonize(self, frame: pl.DataFrame, spec: SliceSpec) -> pl.DataFrame:
        if frame.height == 0:
            return frame
        casts = {
            c: pl.String
            for c in ("unit", "item", "geo", "nace", "cpa", "indic", "market", "flag", "period")
            if c in frame.columns
        }
        frame = frame.with_columns([pl.col(c).cast(t) for c, t in casts.items()])
        if spec.value_col in frame.columns:
            frame = frame.with_columns(pl.col(spec.value_col).cast(pl.Float64))
        if "year" in frame.columns:
            frame = frame.with_columns(pl.col("year").cast(pl.Int32))
        if "geo" in frame.columns:
            frame = frame.filter(~pl.col("geo").is_in(self._excluded()))
        order = [
            c
            for c in (
                "unit",
                "market",
                "item",
                "indic",
                "nace",
                "cpa",
                "geo",
                "period",
                "year",
                spec.value_col,
                "flag",
            )
            if c in frame.columns
        ]
        return frame.select(order)

    def _archive(self, spec: SliceSpec, payload: bytes) -> None:
        import gzip

        path = self._data_dir / "raw" / spec.flow / f"{spec.archive_key}.json.gz"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gzip.compress(payload, compresslevel=6))

    # --- Labels --------------------------------------------------------------------------

    def _absorb_labels(self, data: JsonStatDataset) -> None:
        for dim, labels in data.labels.items():
            self._labels["coicop18" if dim == "coicop" else dim].update(labels)
        for dim, codes in data.categories.items():
            for code in codes:
                self._labels["coicop18" if dim == "coicop" else dim].setdefault(code, code)

    async def _ensure_labels(self) -> None:
        if not self._labels_loaded:
            stored = await self._db.read_labels()
            for dim, mapping in stored.items():
                self._labels[dim].update(mapping)
            self._labels_loaded = True

    async def persist_labels(self) -> None:
        await self._ensure_labels()
        await self._db.write_labels(dict(self._labels))

    @property
    async def labels(self) -> dict[str, dict[str, str]]:
        await self._ensure_labels()
        return dict(self._labels)
