"""Ingest: Eurostat slices → parquet partitions, geo discovery, freshness checks, web bundle.

Tables are partitioned by geo (one parquet per country/aggregate). A full refresh
re-downloads every slice; an incremental one re-downloads from (latest stored
period − ``lookback_months``) so revisions of recent months are picked up and
replaces exactly those rows. Raw JSON-stat payloads are archived gzipped.
"""

import asyncio
import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import polars as pl

from .calendar import ReleaseEvent
from .config import AppConfig
from .eurostat import EurostatClient, JsonStatDataset
from .store import ALL_TABLES, HICP_TABLES, WEB_HEADLINE_UNITS, Store

logger = logging.getLogger(__name__)

GROUPS: dict[str, tuple[str, ...]] = {
    "hicp": HICP_TABLES,
    "ppi": ("ppi",),
    "import_prices": ("import_prices",),
    "all": ALL_TABLES,
}
HICP_GROUP_FOR_KIND = {
    "hicp_flash": "hicp",
    "hicp_final": "hicp",
    "ppi": "ppi",
    "import_prices": "import_prices",
}
DIVISIONS = [f"CP{ i:02d}" for i in range(1, 13)]
HEADLINE_BASE = ["TOTAL", *DIVISIONS]
RENAME_HICP = {"coicop18": "item", "time": "period"}
# Legacy first-published dataset (1997-2025): analytical aggregates that exist there.
LEGACY_AGGREGATES = [
    "GD",
    "FOOD",
    "FOOD_P",
    "FOOD_P_X_ALC_TBC",
    "FOOD_NP",
    "FOOD_S",
    "IGD",
    "IGD_NNRG",
    "IGD_NNRG_D",
    "IGD_NNRG_SD",
    "IGD_NNRG_ND",
    "NRG",
    "ELC_GAS",
    "FUEL",
    "SERV",
    "SERV_COM",
    "SERV_HOUS",
    "SERV_MSC",
    "SERV_REC",
    "SERV_REC_X_HOA",
    "SERV_REC_HOA",
    "SERV_TRA",
    "NRG_FOOD_NP",
    "NRG_FOOD_S",
    "EDUC_HLTH_SPR",
    "FROOPP",
    "TOT_X_FOOD_S",
    "TOT_X_ALC_TBC",
    "TOT_X_TBC",
    "TOT_X_NRG",
    "TOT_X_NRG_FOOD",
    "TOT_X_NRG_FOOD_NP",
    "TOT_X_NRG_FOOD_S",
    "TOT_X_FUEL",
    "TOT_X_HOUS",
    "TOT_X_EDUC_HLTH_SPR",
    "TOT_X_FROOPP",
    "AP",
    "AP_NRG",
    "APF",
    "APM",
    "TOT_X_AP",
    "TOT_X_APF",
    "TOT_X_APM",
]
# Code recodes between the legacy and the ECOICOP ver.2 classifications.
LEGACY_RECODES = {"item": {"CP00": "TOTAL"}}
# Aggregates whose "children" are not derivable from the code prefix.
AGGREGATE_CHILDREN = {
    "FOOD": ["FOOD_NP", "FOOD_P"],
    "NRG": ["ELC_GAS", "FUEL"],
    "TOTAL": DIVISIONS,
}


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
    # Rows of the partition that this slice replaces (constant column values).
    subset: dict[str, str] = field(default_factory=dict)
    # Frozen slices (legacy datasets) are always downloaded in full and replace only
    # rows with period <= max_period within the subset.
    max_period: str | None = None
    recodes: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def frozen(self) -> bool:
        return self.max_period is not None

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
    def __init__(self, cfg: AppConfig, client: EurostatClient, store: Store) -> None:
        self._cfg = cfg
        self._client = client
        self._store = store
        self._labels: dict[str, dict[str, str]] = defaultdict(dict)
        self._load_labels()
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
        result["hicp_latest"] = result["hicp_first_release"] = await geos_of(
            "prc_hicp_minr", coicop18="TOTAL", unit="RCH_A"
        )
        result["hicp_weights"] = await geos_of("prc_hicp_iw", coicop18="TOTAL", statinfo="IW")
        result["hicp_contributions"] = await geos_of(
            "prc_hicp_ctr", coicop18="TOTAL", unit="PC_PNT"
        )
        ppi_geos: set[str] = set()
        for market in scope.ppi_markets:
            ppi_geos |= set(
                await geos_of(
                    market.flow,
                    nace_r2="B-D",
                    s_adj="NSA",
                    indic_bt=market.indicator,
                    unit="PCH_SM",
                )
            )
        result["ppi"] = sorted(ppi_geos)
        result["import_prices"] = await geos_of(
            scope.import_flow, cpa2_1="CPA_B-D", s_adj="NSA", indic_bt="PRC_IMP", unit="PCH_SM"
        )
        self._geos = result
        (self._store.root / "scope.json").write_text(json.dumps(result, indent=1))
        return result

    def load_geos(self) -> dict[str, list[str]]:
        if not self._geos:
            path = self._store.root / "scope.json"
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
        if table == "hicp_first_release":
            scope = self._cfg.scope
            specs = [
                SliceSpec(
                    table,
                    "prc_hicp_fpd",
                    {"geo": geo, "unit": unit},
                    RENAME_HICP,
                    ("freq",),
                    {},
                    "period",
                    "value",
                    f"{geo}_{unit}",
                    {"unit": unit},
                )
                for unit in scope.first_release_units
            ]
            # Flash history 2017-2025 comes from the legacy first-published dataset (CP00 = TOTAL).
            specs.append(
                SliceSpec(
                    table,
                    "prc_hicp_fp",
                    {
                        "geo": geo,
                        "coicop": ["CP00", *DIVISIONS, *LEGACY_AGGREGATES],
                        "unit": scope.legacy_flash_units,
                        "release": "FLS",
                    },
                    {"coicop": "item", "time": "period"},
                    ("freq",),
                    {},
                    "period",
                    "value",
                    f"{geo}_legacy_flash",
                    {"release": "FLS"},
                    scope.legacy_flash_max_period,
                    LEGACY_RECODES,
                )
            )
            return specs
        if table == "hicp_weights":
            return [
                SliceSpec(
                    table,
                    "prc_hicp_iw",
                    {"geo": geo, "statinfo": "IW"},
                    {"coicop18": "item", "time": "year"},
                    ("freq", "statinfo"),
                    {},
                    "year",
                    "weight",
                    geo,
                )
            ]
        if table == "hicp_contributions":
            return [
                SliceSpec(
                    table,
                    "prc_hicp_ctr",
                    {"geo": geo, "unit": "PC_PNT"},
                    RENAME_HICP,
                    ("freq", "unit"),
                    {},
                    "period",
                    "contribution",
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
                        "indic_bt": m.indicator,
                        "s_adj": "NSA",
                        "nace_r2": scope.ppi_nace,
                        "unit": scope.ppi_units,
                    },
                    {"nace_r2": "nace", "time": "period"},
                    ("freq", "indic_bt", "s_adj"),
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
                    {"cpa2_1": "cpa", "indic_bt": "indic", "time": "period"},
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
        "prc_hicp_fpd": {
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
        "prc_hicp_ctr": {
            "geo": "EA",
            "coicop18": "TOTAL",
            "unit": "PC_PNT",
            "sinceTimePeriod": "2020-01",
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
                    "indic_bt": market.indicator,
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
            known = await self._store.get_stamp(flow)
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
                    except httpx.HTTPStatusException as error:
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
        await self._persist_labels()
        stamps = await self.updated_stamps(group)
        for flow, updated in stamps.items():
            if updated is not None:
                await self._store.set_stamp(flow, updated)
                report.updated[flow] = updated.isoformat()
        return report.finish()

    async def _ingest_slice(self, spec: SliceSpec, *, full: bool, report: IngestReport) -> int:
        geo = spec.filters["geo"]
        filters = dict(spec.filters)
        partition = self._store.read_partition(spec.table, geo)
        same = partition
        others = None
        if (
            partition is not None
            and spec.subset
            and all(c in partition.columns for c in spec.subset)
        ):
            cond = None
            for column, value in spec.subset.items():
                term = pl.col(column) == value
                cond = term if cond is None else cond & term
            if spec.max_period:
                cond = cond & (pl.col(spec.period_col) <= spec.max_period)
            same = partition.filter(cond)
            others = partition.filter(~cond)
        # Incremental: re-download from (latest stored period − lookback) and replace those rows.
        # Frozen slices (legacy datasets) are always downloaded in full.
        cutoff: str | None = None
        if (
            not full
            and not spec.frozen
            and same is not None
            and same.height
            and spec.period_col == "period"
        ):
            latest = same[spec.period_col].max()
            cutoff = pl.select(
                pl.lit(latest)
                .str.to_date("%Y-%m")
                .dt.offset_by(f"-{self._cfg.ingest.lookback_months}mo")
                .dt.strftime("%Y-%m")
            ).item()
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
        for column, mapping in spec.recodes.items():
            if column in frame.columns:
                frame = frame.with_columns(pl.col(column).replace(mapping))
        if spec.max_period:
            frame = frame.filter(pl.col(spec.period_col) <= spec.max_period)
        frame = self._harmonize(frame, spec)

        if frame.height == 0:
            # Nothing published for this slice. Full refresh: the subset disappears (keep the
            # other subsets). Incremental: never wipe data because of one empty answer.
            if full:
                if others is not None and others.height:
                    self._store.write_partition(spec.table, geo, others)
                else:
                    self._store.drop_partition(spec.table, geo)
            logger.info("%s %s: empty slice (%s)", spec.table, geo, "full" if full else "kept")
            return 0

        # Rows to preserve from the existing partition: the rows outside the subset (other
        # units / markets / periods), and — on an incremental run — everything older than
        # the re-downloaded window.
        keep = None
        if not full and not spec.frozen and same is not None and same.height:
            keep = same.filter(pl.col(spec.period_col) < cutoff) if cutoff else None
        parts = [p for p in (others, keep, frame) if p is not None and p.height]
        result = parts[0] if len(parts) == 1 else pl.concat(parts, how="vertical_relaxed")
        self._store.write_partition(spec.table, geo, result)
        logger.info(
            "%s %s: %d rows (cutoff=%s)", spec.table, spec.archive_key, result.height, cutoff
        )
        return frame.height

    def _harmonize(self, frame: pl.DataFrame, spec: SliceSpec) -> pl.DataFrame:
        if frame.height == 0:
            return frame
        casts = {
            c: pl.String
            for c in (
                "unit",
                "item",
                "geo",
                "release",
                "nace",
                "cpa",
                "indic",
                "market",
                "flag",
                "period",
            )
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
                "release",
                "nace",
                "cpa",
                "indic",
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
        self._store.archive_raw(spec.flow, spec.archive_key, payload)

    # --- Labels --------------------------------------------------------------------------

    def _absorb_labels(self, data: JsonStatDataset) -> None:
        for dim, labels in data.labels.items():
            self._labels["coicop18" if dim == "coicop" else dim].update(labels)
        for dim, codes in data.categories.items():
            for code in codes:
                self._labels["coicop18" if dim == "coicop" else dim].setdefault(code, code)

    def _load_labels(self) -> None:
        path = self._store.root / "labels.json"
        if path.exists():
            self._labels = defaultdict(dict, json.loads(path.read_text()))

    async def _persist_labels(self) -> None:
        await asyncio.to_thread(
            lambda: (self._store.root / "labels.json").write_text(
                json.dumps(self._labels, ensure_ascii=False, indent=1)
            )
        )

    @property
    def labels(self) -> dict[str, dict[str, str]]:
        return self._labels

    # --- Web bundle -------------------------------------------------------------------------

    def headline_items(self) -> list[str]:
        """TOTAL, the 12 divisions, the flash aggregates and every analytical aggregate."""
        base = set(HEADLINE_BASE)
        try:
            ea = self._store.read_partition("hicp_latest", "EA")
            if ea is not None and ea.height:
                latest = ea.filter(pl.col("unit") == "RCH_A")["period"].max()
                aggregates = ea.filter(
                    pl.col("unit") == "RCH_A",
                    pl.col("period") == latest,
                    ~pl.col("item").str.starts_with("CP"),
                )["item"].to_list()
                base |= set(aggregates)
        except Exception:  # noqa: BLE001 — no partition yet
            pass
        try:
            flash = (
                self._store.scan_table("hicp_first_release")
                .filter(pl.col("release") == "FLS", pl.col("geo") == "EA")
                .select("item")
                .unique()
                .collect()["item"]
                .to_list()
            )
        except Exception:  # noqa: BLE001 — no partition yet
            flash = []
        return sorted(base | set(flash))

    async def build_web_bundle(self, releases: list[ReleaseEvent]) -> dict[str, Any]:
        """Materialise the browser bundle from the server tables and write manifest.json."""
        items = self.headline_items()
        files: dict[str, Any] = {}
        tables_meta: dict[str, Any] = {}
        for name, table, extra_filter in (
            ("headline_latest", "hicp_latest", pl.col("unit").is_in(WEB_HEADLINE_UNITS)),
            (
                "headline_first_release",
                "hicp_first_release",
                pl.col("unit").is_in(WEB_HEADLINE_UNITS),
            ),
            ("weights", "hicp_weights", pl.lit(True)),
        ):
            frame = (
                self._store.scan_table(table)
                .filter(pl.col("item").is_in(items), extra_filter)
                .collect(engine="streaming")
            )
            files[name] = self._store.write_web_file(f"{name}.parquet", _parquet_bytes(frame))
            tables_meta[name] = {"rows": frame.height}
        contrib = self._store.read_table("hicp_contributions")
        files["contributions"] = self._store.write_web_file(
            "contributions.parquet", _parquet_bytes(contrib)
        )
        tables_meta["contributions"] = {"rows": contrib.height}

        label_sets = {
            "geo": self._labels.get("geo", {}),
            "item": self._labels.get("coicop18", {}),
            "unit": {
                **self._labels.get("unit", {}),
                "RCH_A": "Annual rate of change (y/y, %)",
                "RCH_M": "Monthly rate of change (m/m, %)",
                "PC_PNT": "Percentage point",
                "PCH_SM": "Annual rate of change (y/y, %)",
                "PCH_PRE": "Monthly rate of change (m/m, %)",
                "I15": "Index, 2015=100",
                "I21": "Index, 2021=100",
                "I25": "Index, 2025=100",
            },
            "nace": self._labels.get("nace_r2", {}),
            "cpa": self._labels.get("cpa2_1", {}),
            "release": {
                "FLS": "Flash estimate (first release)",
                "FIN": "Final (first publication)",
                **{f"SA{y}": f"Statistical annex {y}" for y in range(2012, 2033)},
            },
        }
        files["labels"] = self._store.write_web_json("labels.json", label_sets)

        today = datetime.now(UTC).date()
        window = [
            e
            for e in releases
            if today - timedelta(days=120) <= e.day <= today + timedelta(days=400)
        ]
        files["releases"] = self._store.write_web_json(
            "releases.json",
            [
                {"day": e.day.isoformat(), "kind": e.kind, "title": e.title, "at": e.at.isoformat()}
                for e in window
            ],
        )

        latest = self._latest_periods()
        stamps = {
            k: v.isoformat() for k, v in (await self.updated_stamps()).items() if v is not None
        }
        for table in ALL_TABLES:
            tables_meta[table] = await asyncio.to_thread(
                self._store.table_summary, table, "year" if table == "hicp_weights" else "period"
            )
        meta = {
            "generated_at": datetime.now(UTC).isoformat(),
            "latest_periods": latest,
            "dataset_updated": stamps,
            "tables": tables_meta,
            "headline_items": items,
            "next_releases": [
                {"day": e.day.isoformat(), "kind": e.kind, "title": e.title}
                for e in window
                if e.day >= today
            ][:12],
            "geo_excluded": self._cfg.scope.exclude_geos,
        }
        files["meta"] = self._store.write_web_json("meta.json", meta)
        manifest = {"generated_at": meta["generated_at"], "files": files}
        self._store.write_manifest(manifest)
        return manifest

    def _latest_periods(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        try:
            row = (
                self._store.scan_table("hicp_latest")
                .filter(pl.col("item") == "TOTAL", pl.col("unit") == "RCH_A", pl.col("geo") == "EA")
                .select(
                    pl.col("period").max().alias("latest"),
                    pl.col("period").filter(pl.col("flag") != "e").max().alias("latest_final"),
                )
                .collect()
                .to_dicts()[0]
            )
            out["hicp"] = {"latest": row["latest"], "latest_final": row["latest_final"]}
        except Exception:  # noqa: BLE001
            out["hicp"] = None
        for table, col, code in (("ppi", "nace", "B-D"), ("import_prices", "cpa", "CPA_B-D")):
            try:
                geos = self._store.partition_geos(table)
                out[table] = (
                    self._store.scan_table(table)
                    .filter(
                        pl.col(col) == code,
                        pl.col("unit") == "PCH_SM",
                        pl.col("geo").is_in(["EA21", "EA20", "EU27_2020"]),
                    )
                    .select(pl.col("period").max().alias("latest"))
                    .collect()
                    .to_dicts()[0]["latest"]
                    if geos
                    else None
                )
            except Exception:  # noqa: BLE001
                out[table] = None
        return out


def _parquet_bytes(frame: pl.DataFrame) -> bytes:
    import io

    buffer = io.BytesIO()
    frame.write_parquet(buffer, compression="zstd", statistics=True)
    return buffer.getvalue()
