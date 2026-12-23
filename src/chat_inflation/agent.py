"""Server-side agent: model → typed tools (executed against PostgreSQL) → JSON final answer.

The browser sends the conversation to ``POST /api/agent`` and consumes the event stream
(``step`` / ``tool`` / ``final`` / ``error``). Tool results stay in the browser (each
event carries the full result set, capped at ``max_rows_per_view``); only a compact
preview goes back to the model. The final message must be JSON
``{"summary": ..., "views": [...]}`` referencing result ids.
"""

import json
import math
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .config import AppConfig
from .llm import LLMClient
from .query import QueryService

# ECOICOP ver.2 has 13 divisions (CP13 = residents' consumption abroad)
DIVISIONS = [f"CP{i:02d}" for i in range(1, 14)]
DEFAULT_COMPARE = [
    "EA", "EU27_2020", "DE", "FR", "IT", "ES", "NL", "BE", "AT", "PL", "PT", "IE", "FI", "GR",
    "LU", "SK", "SI", "EE", "LV", "LT", "CY", "MT", "HR", "BG", "CZ", "DK", "SE", "HU", "RO",
    "NO", "CH", "IS",
]
STEER_MESSAGE = (
    "Please answer now in the required JSON format using the data you already have; "
    "if a query failed, say so in the summary instead of retrying."
)

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```")


def parse_final(content: str) -> dict[str, Any]:
    """Extract the JSON final answer from a model message (tolerates prose around it)."""

    def try_parse(s: str) -> dict[str, Any] | None:
        try:
            obj = json.loads(s)
        except ValueError:
            return None
        if isinstance(obj, dict) and isinstance(obj.get("summary"), str):
            views = obj.get("views")
            return {"summary": obj["summary"], "views": views if isinstance(views, list) else []}
        return None

    text = content.strip()
    direct = try_parse(text)
    if direct:
        return direct
    fence = _FENCE_RE.search(text)
    if fence and (from_fence := try_parse(fence.group(1).strip())):
        return from_fence
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start and (inner := try_parse(text[start : end + 1])):
        return inner
    return {"summary": text, "views": []}


@dataclass
class ToolResult:
    id: str
    sql: str
    title: str
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    elapsed_ms: int = 0
    error: str | None = None

    def for_model(self, preview: int = 25) -> dict[str, Any]:
        if self.error:
            return {"id": self.id, "error": self.error}
        return {
            "id": self.id,
            "columns": self.columns,
            "row_count": self.row_count,
            "truncated": self.truncated,
            "rows": [[r.get(c) for c in self.columns] for r in self.rows[:preview]],
            "elapsed_ms": self.elapsed_ms,
        }

    def for_client(self, max_rows: int) -> dict[str, Any]:
        payload = {
            "id": self.id,
            "sql": self.sql,
            "title": self.title,
            "columns": self.columns,
            "rows": self.rows[:max_rows],
            "row_count": self.row_count,
            "truncated": self.truncated,
            "elapsed_ms": self.elapsed_ms,
        }
        if self.error:
            payload["error"] = self.error
        return payload


@dataclass
class ToolContext:
    db: Any  # Database
    queries: QueryService
    labels: dict[str, dict[str, str]]
    latest: dict[str, Any]
    today: str
    max_rows: int = 5000


class ToolError(Exception):
    pass


def q(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def period(value: Any, name: str) -> str:
    s = str(value or "").strip()
    if not re.fullmatch(r"\d{4}(-\d{2})?", s):
        raise ToolError(f'{name} must look like YYYY or YYYY-MM, got "{s}"')
    return s if len(s) == 7 else f"{s}-01"


def str_list(value: Any, name: str, max_n: int = 60) -> list[str]:
    if value is None or value == "":
        return []
    items = value if isinstance(value, list) else str(value).split(",")
    items = [s.strip() for s in items if str(s).strip()]
    if not items or len(items) > max_n:
        raise ToolError(f"{name}: pass at most {max_n} codes")
    return [str(s) for s in items]


def num(value: Any, name: str, fallback: float, lo: float, hi: float) -> float:
    if value is None or value == "":
        return fallback
    try:
        n = float(value)
    except (TypeError, ValueError) as error:
        raise ToolError(f"{name} must be a number") from error
    return min(hi, max(lo, math.floor(n)))


def label_of(labels: dict[str, str] | None, code: str) -> str:
    return (labels or {}).get(code, code)


def resolve_geo(ctx: ToolContext, name: Any) -> str:
    raw = str(name or "").strip()
    if not raw:
        raise ToolError('geo is required (e.g. EA, DE, "Euro area", "Germany")')
    geo_labels = ctx.labels.get("geo", {})
    upper = raw.upper()
    if upper in geo_labels:
        return upper
    lower = raw.lower()
    exact = [k for k, v in geo_labels.items() if v.lower() == lower]
    if len(exact) == 1:
        return exact[0]
    hits = [k for k, v in geo_labels.items() if lower in v.lower()]
    countries = [k for k in hits if not re.search(r"Euro area|European Union|EEA", geo_labels[k])]
    if len(countries) == 1:
        return countries[0]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise ToolError(f'Ambiguous geo "{raw}": {", ".join(hits[:8])}')
    raise ToolError(f'Unknown geo "{raw}". Known examples: EA, EU27_2020, DE, FR, IT, ES.')


def resolve_item(ctx: ToolContext, name: Any) -> str:
    raw = str(name or "").strip()
    if not raw:
        raise ToolError(
            "item is required (e.g. TOTAL, CP01, FOOD, NRG). Use search_items for codes."
        )
    item_labels = ctx.labels.get("coicop18", {}) or ctx.labels.get("item", {})
    if raw in item_labels:
        return raw
    lower = raw.lower()
    exact = [k for k, v in item_labels.items() if v.lower() == lower]
    if len(exact) == 1:
        return exact[0]
    hits = [k for k, v in item_labels.items() if lower in v.lower()]
    if len(hits) == 1:
        return hits[0]
    raise ToolError(
        f'Unknown item "{raw}". Call search_items first; candidates: {", ".join(hits[:6]) or "none"}'
    )


def unit(value: Any, fallback: str) -> str:
    u = str(value or fallback).upper().replace("RCH_M12", "RCH_A")
    if u not in ("RCH_A", "RCH_M", "I15", "I25"):
        raise ToolError(f"unit must be one of RCH_A, RCH_M, I15, I25 (got {u})")
    return u


def sts_geo(ctx: ToolContext, name: Any) -> str:
    raw = str(name or "").strip()
    lower = raw.lower()
    if raw == "EA" or lower in ("euro area", "euroarea"):
        return "EA21"
    if raw == "EU" or lower in ("eu",) or "european union" in lower:
        return "EU27_2020"
    return resolve_geo(ctx, raw)


def sts_unit(value: Any) -> str:
    u = str(value or "PCH_SM").upper()
    if u not in ("PCH_SM", "PCH_PRE", "I15", "I21"):
        raise ToolError(f"unit must be one of PCH_SM, PCH_PRE, I15, I21 (got {u})")
    return u


async def _run_sql(ctx: ToolContext, sql: str, title: str) -> ToolResult:
    result = await ctx.queries.execute(sql)
    return ToolResult(
        id=f"r{random.randint(0, 10**6)}",
        sql=result.sql,
        title=title,
        columns=result.columns,
        rows=result.rows,
        row_count=result.row_count,
        truncated=result.truncated,
        elapsed_ms=result.elapsed_ms,
        error=result.error,
    )


# --- typed tools -----------------------------------------------------------------------------------------


async def latest_inflation(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    geos = [resolve_geo(ctx, g) for g in str_list(args.get("geos") or args.get("geo"), "geos")]
    if not geos:
        raise ToolError("geos: at least one country/aggregate is required")
    items = [resolve_item(ctx, i) for i in str_list(args.get("items") or args.get("item"), "items")]
    if not items:
        items = ["TOTAL"]
    u = unit(args.get("unit"), "RCH_A")
    months = int(num(args.get("months"), "months", 12, 1, 60))
    sql = (
        f"SELECT item, geo, period, value, flag FROM hicp_latest "
        f"WHERE geo IN ({', '.join(map(q, geos))}) AND item IN ({', '.join(map(q, items))}) "
        f"AND unit = {q(u)} AND period IN (SELECT DISTINCT period FROM hicp_latest "
        f"WHERE unit = {q(u)} ORDER BY period DESC LIMIT {months}) "
        "ORDER BY item, geo, period DESC"
    )
    return await _run_sql(ctx, sql, f"Latest HICP {u} — {', '.join(items)} — {len(geos)} geos")


async def inflation_series(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    geo = resolve_geo(ctx, args.get("geo") or "EA")
    item = resolve_item(ctx, args.get("item") or "TOTAL")
    u = unit(args.get("unit"), "RCH_A")
    start = period(args["start"], "start") if args.get("start") else None
    end = period(args["end"], "end") if args.get("end") else None
    where = [f"geo = {q(geo)}", f"item = {q(item)}", f"unit = {q(u)}"]
    if start:
        where.append(f"period >= {q(start)}")
    if end:
        where.append(f"period <= {q(end)}")
    sql = (
        f"SELECT period, value, flag FROM hicp_latest WHERE {' AND '.join(where)} "
        "ORDER BY period DESC LIMIT 480"
    )
    return await _run_sql(ctx, sql, f"HICP {u} — {item} — {geo}")


async def compare_geos(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    item = resolve_item(ctx, args.get("item") or "TOTAL")
    u = unit(args.get("unit"), "RCH_A")
    requested = [resolve_geo(ctx, g) for g in str_list(args.get("geos"), "geos")]
    geos = requested or DEFAULT_COMPARE
    p = period(args["period"], "period") if args.get("period") else None
    period_expr = (
        q(p)
        if p
        else (
            f"(SELECT max(period) FROM hicp_latest WHERE item = {q(item)} AND unit = {q(u)} "
            f"AND geo = {q(geos[0])})"
        )
    )
    sql = (
        f"SELECT geo, period, value, flag FROM hicp_latest WHERE item = {q(item)} "
        f"AND unit = {q(u)} AND period = {period_expr} AND geo IN ({', '.join(map(q, geos))}) "
        "ORDER BY value DESC"
    )
    return await _run_sql(ctx, sql, f"HICP {u} by country — {item}")


WEIGHT_ROUNDING = 0.005  # published weights are rounded to 0.01 per mille


def _reconcile_contributions(
    rows: list[dict[str, Any]],
    *,
    rate: float | None,
    top_weight: float | None,
    weight_key: str,
) -> dict[str, Any] | None:
    """Match the components' contributions to the aggregate's published rate.

    Same logic as the contributions page of the inflation_web dashboard
    (contributions_model.js, `reconcile`): when the components' published weights add
    up to the aggregate's weight within the rounding margin of published weights
    (0.01 per mille), whatever separates their contributions from the published rate
    is noise and is spread over them in proportion to their weights, so the sum
    matches the published rate exactly. When they do not, part of the aggregate lies
    outside the selection and its share of the rate is returned as an 'OTHERS' row.
    """
    if rate is None or not rows:
        return None
    weights = [float(r.get(weight_key) or 0) for r in rows]
    published = [w for w in weights if w > 0]
    gap = rate - sum(float(r.get("contribution_pp") or 0) for r in rows)
    carries_whole_weight = (
        top_weight is not None
        and top_weight > 0
        and bool(published)
        and abs(top_weight - sum(published)) <= WEIGHT_ROUNDING * (len(published) + 1)
    )
    if carries_whole_weight and sum(weights) > 0:
        for row, w in zip(rows, weights, strict=True):
            row["contribution_pp"] = round(float(row.get("contribution_pp") or 0) + gap * w / sum(weights), 3)
        return None
    return None if abs(gap) < 0.001 else {"item": "OTHERS", "contribution_pp": round(gap, 3)}


async def contributions(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Contributions to the annual inflation rate of one geo.

    Monthly (any month): c_i = weight_i(year) / 1000 × annual rate_i — this is exactly how
    Eurostat's published series (prc_hicp_ctr) is built (verified to rounding).
    Annual (year averages): exact chain-linking decomposition with the weights of BOTH
    years: c_i = 100 × [(w_i^t/1000)·Ī_i(t) − (w_i^{t−1}/1000)·Ī_i(t−1)] / Ī_A(t−1).

    The components are then reconciled with the aggregate's published rate, following the
    logic of the inflation_web dashboard: when their weights add up to the aggregate's
    weight (within published rounding) the residual is redistributed proportionally to
    weights so the sum matches the published rate; otherwise the residual is an 'OTHERS' row.
    """
    geo = resolve_geo(ctx, args.get("geo") or "EA")
    requested = [resolve_item(ctx, i) for i in str_list(args.get("items"), "items")]
    items = requested or DIVISIONS
    level = str(args.get("level") or "monthly").lower()
    if level not in ("monthly", "annual"):
        raise ToolError("level must be monthly | annual")

    if level == "monthly":
        p = period(args.get("period"), "period") if args.get("period") else None
        if not p:
            p = ctx.latest.get("hicp", {}).get("latest") if isinstance(ctx.latest.get("hicp"), dict) else None
        if not p:
            raise ToolError("period: no latest period known yet, pass one (YYYY-MM)")
        year = int(p[:4])
        if ctx.latest.get("hicp") and p > (ctx.latest["hicp"].get("latest") or p):
            raise ToolError(f"period {p} is newer than the mirrored data")
        list_sql = ", ".join(map(q, items))
        sql = (
            f"WITH r AS (SELECT item, value AS rate FROM hicp_latest WHERE geo = {q(geo)} "
            f"AND unit = 'RCH_A' AND period = {q(p)} AND item IN ({list_sql})), "
            f"w AS (SELECT item, weight FROM hicp_weights WHERE geo = {q(geo)} AND year = {year} "
            f"AND item IN ({list_sql})), "
            f"t AS (SELECT weight FROM hicp_weights WHERE geo = {q(geo)} AND year = {year} "
            "AND item = 'TOTAL') "
            "SELECT r.item, COALESCE(i.label, r.item) AS label, r.rate AS yoy_rate, w.weight, "
            "ROUND((w.weight / NULLIF(t.weight, 0) * r.rate)::numeric, 3) AS contribution_pp "
            "FROM r JOIN w ON r.item = w.item CROSS JOIN t "
            "LEFT JOIN labels i ON i.dim = 'coicop18' AND i.code = r.item "
            "ORDER BY contribution_pp DESC"
        )
        result = await _run_sql(ctx, sql, f"Contributions to {label_of(ctx.labels.get('geo'), geo)} inflation — {p}")
        if not result.error and result.rows:
            headline = await ctx.db.one(
                "SELECT value FROM hicp_latest WHERE geo = %s AND item = 'TOTAL' AND unit = 'RCH_A' AND period = %s",
                (geo, p),
            )
            top_weight = await ctx.db.one(
                "SELECT weight FROM hicp_weights WHERE geo = %s AND year = %s AND item = 'TOTAL'", (geo, year)
            )
            rate = float(headline) if headline is not None else None
            others = _reconcile_contributions(
                result.rows,
                rate=rate,
                top_weight=float(top_weight) if top_weight is not None else None,
                weight_key="weight",
            )
            if others is not None:
                result.rows.append({
                    **others,
                    "label": "Aggregate outside the selection",
                    "yoy_rate": None,
                    "weight": None,
                })
            total = round(sum(float(r.get("contribution_pp") or 0) for r in result.rows), 3)
            result.rows.append({
                "item": "SUM",
                "label": f"Sum of {len(result.rows) - 1} components",
                "yoy_rate": rate,
                "weight": None,
                "contribution_pp": total,
            })
            result.row_count = len(result.rows)
        return result

    # annual: exact dual-weight decomposition on annual-average index levels
    year = int(num(args.get("year"), "year", 0, 1996, 2100)) if args.get("year") else None
    if not year:
        raise ToolError("year (YYYY) is required for level='annual'")
    if year - 1 < 1996:
        raise ToolError("annual contributions need weights of year t and t-1; the mirror starts 1996")
    has_weights = await ctx.db.one(
        "SELECT 1 FROM hicp_weights WHERE geo = %s AND year IN (%s, %s) AND item = 'TOTAL' LIMIT 1",
        (geo, year, year - 1),
    )
    if not has_weights:
        raise ToolError(f"no HICP weights for {geo} in {year - 1}/{year} — annual contributions unavailable")
    list_sql = ", ".join(map(q, items))
    like_t, like_t1 = f"'{year}-%'", f"'{year - 1}-%'"
    sql = (
        f"WITH a AS (SELECT item, substr(period, 1, 4)::int AS year, AVG(value)::float8 AS idx "
        f"FROM hicp_latest WHERE geo = {q(geo)} AND unit = 'I25' AND item IN ({list_sql}) "
        f"AND (period LIKE {like_t} OR period LIKE {like_t1}) GROUP BY item, year), "
        f"wt AS (SELECT item, weight FROM hicp_weights WHERE geo = {q(geo)} AND year = {year} "
        f"AND item IN ({list_sql})), "
        f"wp AS (SELECT item, weight FROM hicp_weights WHERE geo = {q(geo)} AND year = {year - 1} "
        f"AND item IN ({list_sql})), "
        f"aa AS (SELECT substr(period, 1, 4)::int AS year, AVG(value)::float8 AS idx FROM hicp_latest "
        f"WHERE geo = {q(geo)} AND unit = 'I25' AND item = 'TOTAL' "
        f"AND (period LIKE {like_t} OR period LIKE {like_t1}) GROUP BY year) "
        "SELECT a.item, COALESCE(i.label, a.item) AS label, a.idx AS avg_index_t, "
        "a_prev.idx AS avg_index_t1, wt.weight AS weight_t, wp.weight AS weight_t1, "
        "ROUND((100 * ((wt.weight / 1000.0) * a.idx - (wp.weight / 1000.0) * a_prev.idx) "
        "/ NULLIF(aa_prev.idx, 0))::numeric, 3) AS contribution_pp "
        "FROM a JOIN a AS a_prev ON a_prev.item = a.item AND a_prev.year = a.year - 1 "
        "JOIN wt ON wt.item = a.item JOIN wp ON wp.item = a.item "
        "JOIN aa AS aa_cur ON aa_cur.year = a.year JOIN aa AS aa_prev ON aa_prev.year = a.year - 1 "
        "LEFT JOIN labels i ON i.dim = 'coicop18' AND i.code = a.item "
        "ORDER BY contribution_pp DESC"
    )
    result = await _run_sql(
        ctx, sql, f"Contributions to {label_of(ctx.labels.get('geo'), geo)} inflation — annual {year}"
    )
    if not result.error and result.rows:
        idx_t = await ctx.db.one(
            "SELECT AVG(value)::float8 FROM hicp_latest WHERE geo = %s AND unit = 'I25' AND item = 'TOTAL' "
            "AND period LIKE %s",
            (geo, f"{year}-%"),
        )
        idx_t1 = await ctx.db.one(
            "SELECT AVG(value)::float8 FROM hicp_latest WHERE geo = %s AND unit = 'I25' AND item = 'TOTAL' "
            "AND period LIKE %s",
            (geo, f"{year - 1}-%"),
        )
        top_weight = await ctx.db.one(
            "SELECT weight FROM hicp_weights WHERE geo = %s AND year = %s AND item = 'TOTAL'", (geo, year)
        )
        rate = 100.0 * (idx_t - idx_t1) / idx_t1 if idx_t is not None and idx_t1 else None
        others = _reconcile_contributions(
            result.rows,
            rate=rate,
            top_weight=float(top_weight) if top_weight is not None else None,
            weight_key="weight_t",
        )
        if others is not None:
            result.rows.append({
                **others,
                "label": "Aggregate outside the selection",
                "avg_index_t": None,
                "avg_index_t1": None,
                "weight_t": None,
                "weight_t1": None,
            })
        total = round(sum(float(r.get("contribution_pp") or 0) for r in result.rows), 3)
        result.rows.append({
            "item": "SUM",
            "label": f"Sum of {len(result.rows) - 1} components",
            "avg_index_t": None,
            "avg_index_t1": None,
            "weight_t": None,
            "weight_t1": None,
            "contribution_pp": total,
        })
        result.row_count = len(result.rows)
    return result


async def search_items(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    query = str(args.get("query") or "").strip()
    if len(query) < 2:
        raise ToolError("query: at least 2 characters")
    dataset = str(args.get("dataset") or "hicp")
    dim = {"ppi": "nace_r2", "import_prices": "cpa2_1"}.get(dataset, "item")
    limit = int(num(args.get("limit"), "limit", 15, 1, 40))
    like = "%" + query.replace("%", "").replace("_", "") + "%"
    sql = (
        f"SELECT code, label FROM labels WHERE dim = {q(dim)} AND "
        f"(lower(label) LIKE lower({q(like)}) OR lower(code) LIKE lower({q(like)})) "
        f"ORDER BY length(label), label LIMIT {limit}"
    )
    return await _run_sql(ctx, sql, f'Search {dataset} codes: "{query}"')


async def release_calendar(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    n = int(num(args.get("n"), "n", 8, 1, 40))
    kind = args.get("kind")
    past = int(num(args.get("past"), "past", 0, 0, 60))
    since = f"CURRENT_DATE - INTERVAL '{past} days'" if past else q(ctx.today)
    where = f"day >= {since}"
    if kind:
        where += f" AND kind = {q(str(kind))}"
    sql = f"SELECT day, kind, title, at_utc FROM releases WHERE {where} ORDER BY day LIMIT {n}"
    return await _run_sql(ctx, sql, "Eurostat release calendar")


def _prices_spec(dataset: str) -> dict[str, str]:
    if dataset == "import_prices":
        return {"table": "import_prices", "codeCol": "cpa", "defaultCode": "CPA_B-D", "indic": "PRC_IMP"}
    return {"table": "ppi", "codeCol": "nace", "defaultCode": "B-D", "indic": ""}


async def prices_latest(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    dataset = "import_prices" if args.get("dataset") == "import_prices" else "ppi"
    spec = _prices_spec(dataset)
    geos = [sts_geo(ctx, g) for g in str_list(args.get("geos") or args.get("geo"), "geos")]
    if not geos:
        geos = ["EA21", "EU27_2020"]
    codes = [c.upper() for c in str_list(args.get("codes") or args.get("code"), "codes")] or [
        spec["defaultCode"]
    ]
    u = sts_unit(args.get("unit"))
    months = int(num(args.get("months"), "months", 12, 1, 120))
    market = str(args.get("market") or "total")
    if dataset == "ppi":
        if market not in ("total", "domestic", "non_domestic"):
            raise ToolError("market must be total | domestic | non_domestic")
        extra = f"AND market = {q(market)}"
        indic_sql = ""
    else:
        extra = ""
        indic_sql = f"AND indic = {q(spec['indic'])}"
    code_list = ", ".join(map(q, codes))
    geo_list = ", ".join(map(q, geos))
    sql = (
        f"SELECT geo, {spec['codeCol']}, period, value, flag FROM {spec['table']} "
        f"WHERE {spec['codeCol']} IN ({code_list}) AND geo IN ({geo_list}) AND unit = {q(u)} "
        f"{indic_sql} {extra} AND period IN (SELECT DISTINCT period FROM {spec['table']} "
        f"WHERE unit = {q(u)} {indic_sql} {extra} ORDER BY period DESC LIMIT {months}) "
        f"ORDER BY geo, {spec['codeCol']}, period DESC"
    )
    label = f"Producer prices ({market} market)" if dataset == "ppi" else "Import prices"
    return await _run_sql(ctx, sql, f"{label} {u} — {', '.join(codes)} — last {months} months")


async def prices_series(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    dataset = "import_prices" if args.get("dataset") == "import_prices" else "ppi"
    spec = _prices_spec(dataset)
    geo = sts_geo(ctx, args.get("geo") or "EA")
    codes = [c.upper() for c in str_list(args.get("codes") or args.get("code"), "codes")] or [
        spec["defaultCode"]
    ]
    u = sts_unit(args.get("unit"))
    start = period(args["start"], "start") if args.get("start") else None
    end = period(args["end"], "end") if args.get("end") else None
    market = str(args.get("market") or "total")
    if dataset == "ppi":
        if market not in ("total", "domestic", "non_domestic"):
            raise ToolError("market must be total | domestic | non_domestic")
        where = [f"market = {q(market)}"]
    else:
        where = [f"indic = {q(spec['indic'])}"]
    where += [f"geo = {q(geo)}", f"{spec['codeCol']} IN ({', '.join(map(q, codes))})", f"unit = {q(u)}"]
    if start:
        where.append(f"period >= {q(start)}")
    if end:
        where.append(f"period <= {q(end)}")
    sql = (
        f"SELECT {spec['codeCol']}, period, value, flag FROM {spec['table']} "
        f"WHERE {' AND '.join(where)} ORDER BY {spec['codeCol']}, period DESC LIMIT 480"
    )
    label = f"Producer prices ({market} market)" if dataset == "ppi" else "Import prices"
    return await _run_sql(ctx, sql, f"{label} {u} — {geo} — {', '.join(codes)}")


# --- tool registry -----------------------------------------------------------------------------------------


def _def(name: str, description: str, parameters: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }


TOOLS: dict[str, dict[str, Any]] = {
    "latest_inflation": {
        "def": _def(
            "latest_inflation",
            "Latest HICP inflation values (default: headline TOTAL, annual rate RCH_A) for one "
            "or more countries/aggregates over the last N months. Geo codes like EA, EU27_2020, "
            "DE or names like \"Germany\" both work.",
            {
                "type": "object",
                "properties": {
                    "geos": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": 'geo codes or names, e.g. ["EA","DE","France"]',
                    },
                    "items": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": 'COICOP item codes (default ["TOTAL"])',
                    },
                    "unit": {
                        "type": "string",
                        "enum": ["RCH_A", "RCH_M"],
                        "description": "RCH_A = annual rate (default), RCH_M = monthly rate",
                    },
                    "months": {"type": "integer", "description": "how many months back (default 12, max 60)"},
                },
            },
        ),
        "run": latest_inflation,
    },
    "inflation_series": {
        "def": _def(
            "inflation_series",
            "Monthly time series of HICP for one geo and item (latest vintage; the newest month "
            "may be a flash estimate). Newest first; use start/end as YYYY-MM to bound.",
            {
                "type": "object",
                "properties": {
                    "geo": {"type": "string"},
                    "item": {"type": "string", "description": "item code, default TOTAL"},
                    "unit": {"type": "string", "enum": ["RCH_A", "RCH_M", "I15", "I25"]},
                    "start": {"type": "string", "description": "YYYY-MM inclusive"},
                    "end": {"type": "string", "description": "YYYY-MM inclusive"},
                },
                "required": ["geo"],
            },
        ),
        "run": inflation_series,
    },
    "compare_geos": {
        "def": _def(
            "compare_geos",
            "Cross-country comparison of one HICP item (default headline) for one month "
            "(default: latest available), sorted from highest to lowest inflation.",
            {
                "type": "object",
                "properties": {
                    "item": {"type": "string"},
                    "unit": {"type": "string", "enum": ["RCH_A", "RCH_M"]},
                    "period": {"type": "string", "description": "YYYY-MM (default latest)"},
                    "geos": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "default: EA, EU27_2020 and all European countries",
                    },
                },
            },
        ),
        "run": compare_geos,
    },
    "contributions": {
        "def": _def(
            "contributions",
            "Contributions of COICOP components to the annual inflation rate of one geo, in "
            "percentage points. level='monthly' (default; period YYYY-MM, default latest) "
            "computes weight share × annual rate with current-year weights — the same formula "
            "Eurostat publishes. level='annual' (year YYYY) uses the exact chain-linking "
            "decomposition with the weights of BOTH year t and t-1 on annual-average indices. "
            "A SUM row is appended; compare it with the headline rate. Weights exist from 1996. "
            "The components are reconciled with the aggregate's published rate: when their "
            "weights add up to the aggregate's weight (within published rounding) the residual "
            "is redistributed proportionally to weights so the sum matches the published rate; "
            "otherwise the remainder is returned as an 'OTHERS' row.",
            {
                "type": "object",
                "properties": {
                    "geo": {"type": "string", "description": "default EA"},
                    "items": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "component item codes (default CP01..CP12); "
                        "use children of a group for sub-contributions",
                    },
                    "level": {"type": "string", "enum": ["monthly", "annual"]},
                    "period": {"type": "string", "description": "YYYY-MM, level=monthly only"},
                    "year": {"type": "integer", "description": "YYYY, level=annual only"},
                },
            },
        ),
        "run": contributions,
    },
    "search_items": {
        "def": _def(
            "search_items",
            "Find COICOP item codes (dataset hicp), NACE codes for producer prices (ppi) or CPA "
            "codes for import prices (import_prices) by label text. Use before querying detail items.",
            {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": 'text to search in the label, e.g. "bread", "energy", "food"',
                    },
                    "dataset": {"type": "string", "enum": ["hicp", "ppi", "import_prices"]},
                    "limit": {"type": "integer"},
                },
                "required": ["query"],
            },
        ),
        "run": search_items,
    },
    "release_calendar": {
        "def": _def(
            "release_calendar",
            "Upcoming (or recent, with past=N days) Eurostat releases: HICP flash (hicp_flash), "
            "HICP final (hicp_final), producer prices (ppi), import prices (import_prices).",
            {
                "type": "object",
                "properties": {
                    "n": {"type": "integer"},
                    "kind": {"type": "string"},
                    "past": {"type": "integer"},
                },
            },
        ),
        "run": release_calendar,
    },
    "run_sql": {
        "def": _def(
            "run_sql",
            "Run one read-only PostgreSQL SELECT over the mirrored tables (see schema in the "
            "system prompt). Always ORDER BY and LIMIT (<= 5000).",
            {
                "type": "object",
                "properties": {
                    "sql": {"type": "string"},
                    "title": {"type": "string", "description": "short title for the result table"},
                },
                "required": ["sql"],
            },
        ),
        "run": lambda args, ctx: _run_sql(ctx, str(args.get("sql") or ""), str(args.get("title") or "SQL result")),
    },
    "prices_latest": {
        "def": _def(
            "prices_latest",
            "Latest producer prices (dataset \"ppi\", NACE codes, default B-D = industry total; "
            "market total|domestic|non_domestic) or import prices (dataset \"import_prices\", CPA "
            "codes, default CPA_B-D). Annual rate PCH_SM by default (PCH_PRE = monthly, I15/I21 = "
            "index). Note: euro area = EA21 (from 2026; EA20 for 2023-2025), EU = EU27_2020.",
            {
                "type": "object",
                "properties": {
                    "dataset": {"type": "string", "enum": ["ppi", "import_prices"]},
                    "geos": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": 'default ["EA21","EU27_2020"]; country codes or names',
                    },
                    "codes": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "NACE (ppi) or CPA (import_prices) codes; default industry total",
                    },
                    "unit": {"type": "string", "enum": ["PCH_SM", "PCH_PRE", "I15", "I21"]},
                    "months": {"type": "integer", "description": "months back (default 12)"},
                    "market": {
                        "type": "string",
                        "enum": ["total", "domestic", "non_domestic"],
                        "description": "ppi only",
                    },
                },
            },
        ),
        "run": prices_latest,
    },
    "prices_series": {
        "def": _def(
            "prices_series",
            "Monthly series of producer prices (dataset \"ppi\") or import prices (dataset "
            "\"import_prices\") for one geo and NACE/CPA codes (default industry total B-D / "
            "CPA_B-D). Newest first; bound with start/end YYYY-MM.",
            {
                "type": "object",
                "properties": {
                    "dataset": {"type": "string", "enum": ["ppi", "import_prices"]},
                    "geo": {"type": "string", "description": 'default EA21 ("euro area" also works)'},
                    "codes": {"type": "array", "items": {"type": "string"}},
                    "unit": {"type": "string", "enum": ["PCH_SM", "PCH_PRE", "I15", "I21"]},
                    "market": {"type": "string", "enum": ["total", "domestic", "non_domestic"]},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                },
            },
        ),
        "run": prices_series,
    },
}

TOOL_DEFS: list[dict[str, Any]] = [t["def"] for t in TOOLS.values()]


async def execute_tool(name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    fail_id = f"r{random.randint(0, 10**6)}"
    tool = TOOLS.get(name)
    if not tool:
        return ToolResult(id=fail_id, sql="", title=name, error=f"Unknown tool {name}")
    started = time.perf_counter()
    try:
        return await tool["run"](args, ctx)
    except ToolError as error:
        return ToolResult(
            id=fail_id, sql="", title=name, elapsed_ms=int((time.perf_counter() - started) * 1000),
            error=str(error),
        )
    except Exception as error:  # noqa: BLE001 — never crash the loop on one tool
        return ToolResult(
            id=fail_id, sql="", title=name, elapsed_ms=int((time.perf_counter() - started) * 1000),
            error=f"{type(error).__name__}: {error}",
        )


class Agent:
    def __init__(self, cfg: AppConfig, client: LLMClient, queries: QueryService, db: Any, prompt: str) -> None:
        self._cfg = cfg
        self._client = client
        self._queries = queries
        self._db = db
        self._prompt = prompt

    def set_prompt(self, prompt: str) -> None:
        self._prompt = prompt

    def _system(
        self, labels: dict[str, dict[str, str]], latest: dict[str, Any], next_releases: list[dict[str, Any]]
    ) -> str:
        """The prompt is rebuilt from live metadata on every request (cheap: reads db caches)."""
        return self._prompt

    async def run(
        self,
        messages: list[dict[str, Any]],
        labels: dict[str, dict[str, str]],
        latest: dict[str, Any],
        next_releases: list[dict[str, Any]],
        emit,
    ) -> None:
        """Run the agent loop, emitting events via ``emit(event_dict)``."""
        today = time.strftime("%Y-%m-%d")
        ctx = ToolContext(db=self._db, queries=self._queries, labels=labels, latest=latest, today=today)
        system = {"role": "system", "content": self._prompt}
        history: list[dict[str, Any]] = [
            m
            for m in messages
            if isinstance(m, dict) and m.get("role") in ("user", "assistant", "tool")
        ]
        max_history = self._cfg.llm.max_history_messages
        if len(history) > max_history:
            tail = history[-max_history:]
            while tail and tail[0].get("role") in ("tool", "assistant"):
                tail = tail[1:]
            history = tail
        if not history or history[0].get("role") != "user":
            raise ValueError("The conversation must start with a user message.")
        steered = False
        for step in range(self._cfg.agent.max_steps):
            emit({"type": "step", "label": "Analyst is thinking…" if step == 0 else f"Step {step + 1}…"})
            message = await self._client.complete([system, *history], TOOL_DEFS)
            calls = message.get("tool_calls") or []
            entry = {"role": "assistant", "content": message.get("content")}
            if calls:
                entry["tool_calls"] = calls
            history.append(entry)
            if not calls:
                answer = parse_final(message.get("content") or "")
                emit({"type": "final", "answer": answer, "raw": message.get("content") or ""})
                return
            if step >= self._cfg.agent.steer_after_steps and not steered:
                steered = True
                history.append({"role": "user", "content": STEER_MESSAGE})
            for call in calls:
                name = (call.get("function") or {}).get("name", "")
                raw_args = (call.get("function") or {}).get("arguments") or "{}"
                emit({"type": "step", "label": f"Running {name}…"})
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    if not isinstance(args, dict):
                        args = {}
                except ValueError:
                    args = {}
                result = await execute_tool(name, args, ctx)
                emit({
                    "type": "tool",
                    "name": name,
                    "arguments": raw_args,
                    "result": result.for_client(self._cfg.agent.max_rows_per_view),
                })
                history.append({
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "name": name,
                    "content": json.dumps(result.for_model()),
                })
        emit({"type": "error", "message": "The analyst needed too many steps. Try a more specific question."})
