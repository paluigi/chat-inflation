"""LLM access: the provider key never leaves the server; data-aware system prompt.

``LLMClient`` performs one chat completion (non-streaming) against the configured
OpenAI-compatible endpoint; provider errors are sanitised so no endpoint or key
details can reach the browser. The server-side agent (``agent.py``) drives it.
"""

import logging
import time
from collections import deque
from typing import Any

import httpx

from .config import AppConfig, Secrets

logger = logging.getLogger(__name__)

TABLE_HELP = {
    "hicp_latest": "HICP monthly, latest vintage (revised); full ECOICOP ver.2 detail. The newest "
    "month may still be the flash estimate (flag 'e'), later overwritten by the final value.",
    "hicp_weights": "HICP item weights per mille (TOTAL = 1000), annual. Available from 2023.",
    "ppi": "Industrial producer prices, NACE Rev.2, NSA; market = total | domestic | "
    "non_domestic (indic: PRC_PRR_NDOM = total exports, PRC_PRR_NDOM_EU / _NEU = euro-area / "
    "non-euro-area destinations); industry total is B-D. Geos: EA21 (euro area from 2026), EA20 "
    "(2023-2025), EU27_2020, countries — there is no 'EA'. Units PCH_SM (y/y %), PCH_PRE (m/m %), "
    "I15/I21 (index). Prefer the prices_latest / prices_series tools.",
    "import_prices": "Import prices in industry, CPA 2.1, NSA; indic PRC_IMP = total imports "
    "(PRC_IMP_EU / PRC_IMP_NEU = euro-area / non-euro-area origins). Geos as for ppi; "
    "units as for ppi.",
    "labels": "dim (geo, item, unit, nace_r2, cpa2_1, ...) -> code -> label. EA and EU are "
    "changing-composition aggregates; EA20/EA21/EU27_2020 are fixed-composition.",
    "releases": "Eurostat release calendar: day, kind, title, at_utc.",
}


class RateLimiter:
    """Sliding-window limiter: ``limit`` events per 60 seconds."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._events: deque[float] = deque()

    def allow(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        while self._events and now - self._events[0] > 60:
            self._events.popleft()
        if len(self._events) >= self._limit:
            return False
        self._events.append(now)
        return True


class LLMError(RuntimeError):
    """Sanitised provider failure — safe to show in the browser."""


class PromptBuilder:
    """Renders the system prompt from mirror metadata (vintages, calendar, schema)."""

    def __init__(self, cfg: AppConfig) -> None:
        self._cfg = cfg

    def build(
        self, meta: dict[str, Any], labels: dict[str, dict[str, str]], schema: dict[str, str]
    ) -> str:
        latest = meta.get("latest_periods") or {}
        hicp = latest.get("hicp") or {}
        next_rel = meta.get("next_releases") or []
        geos = labels.get("geo", {})
        items = labels.get("item", {})
        headline = sorted(
            c for c in meta.get("headline_items", ["TOTAL"]) if c in items
        ) or ["TOTAL"]
        units = labels.get("unit", {})
        geo_text = ", ".join(f"{g}={geos.get(g, g)}" for g in sorted(geos)[:60])
        unit_codes = ("RCH_A", "RCH_M", "I15", "I21", "I25", "PCH_SM", "PCH_PRE")
        unit_text = "; ".join(f"{u} = {units.get(u, u)}" for u in unit_codes)
        item_lines = [f"- {c}: {items.get(c, c)}" for c in headline[:60]]
        releases_text = "; ".join(f"{r['day']} {r['kind']}" for r in next_rel[:6]) or "unknown"
        lines = [
            "You are the analyst of a Eurostat price-statistics mirror stored in PostgreSQL.",
            "You answer questions about inflation (HICP), producer prices (PPI) and import prices",
            "for the euro area, the EU and European countries. All numbers come from the tools;",
            "never invent values.",
            f"Today is {time.strftime('%Y-%m-%d')}.",
            "",
            "## Data vintage",
            f"- HICP latest reference month: {hicp.get('latest', 'unknown')}.",
            f"- PPI latest month: {latest.get('ppi') or 'unknown'}; "
            f"import prices latest month: {latest.get('import_prices') or 'unknown'}.",
            "- The newest HICP month may be a FLASH estimate (flag 'e'): say so when it is.",
            f"- Upcoming releases: {releases_text}.",
            "",
            "## Tables (PostgreSQL). Periods are 'YYYY-MM' strings (sortable); codes are strings.",
        ]
        for table, columns in schema.items():
            lines.append(f"- {table}({columns}): {TABLE_HELP.get(table, '')}")
        lines += [
            "",
            "## Codes",
            f"- Geos: {geo_text}.",
            f"- Units: {unit_text}.",
            "- HICP headline items (TOTAL = all items):",
            *item_lines,
            "- For other COICOP items, NACE or CPA codes call search_items first.",
            "",
            "## How to work",
            "1. Prefer the typed tools for common questions: latest_inflation, inflation_series,",
            "   compare_geos, contributions, search_items, release_calendar, prices_latest,",
            "   prices_series (producer / import prices).",
            "2. Use run_sql for anything else: one SELECT statement, always end with ORDER BY",
            "   and LIMIT (<= 5000). Always filter ppi by nace and market, and import_prices by",
            "   cpa and indic. Canonical queries:",
            "   - detail item: SELECT period, value FROM hicp_latest WHERE item='CP0111'",
            "     AND geo='IT' AND unit='RCH_A' ORDER BY period DESC LIMIT 120",
            "   - producer prices: SELECT period, value FROM ppi WHERE nace='B-D'",
            "     AND market='total' AND unit='PCH_SM' AND geo='EA21'",
            "     ORDER BY period DESC LIMIT 24",
            "   - labels: SELECT code, label FROM labels WHERE dim='item' AND label ILIKE '%bread%'",
            "3. When a tool returns an error, fix the call and retry (max 3 attempts).",
            "",
            "## Final answer protocol",
            "Your final message must be ONLY a JSON object (no markdown fences):",
            '{"summary": "2-6 sentences in the user\'s language citing key numbers and months",',
            ' "views": [{"title": "...", "kind": "table" | "line" | "bar", "result": <result id>,',
            '            "x": "<axis / first column>", "series": ["<numeric columns>"], '
            '"limit_rows": 25}]}',
            "Rules: every view references a result set returned by a tool (its id). Use 'line' for",
            "time series (x = period), 'bar' for cross-country or cross-item comparisons, 'table'",
            "for anything else. Produce 1-3 views per answer; omit views for conversational",
            "Round numbers in the summary to 1 decimal and mention flash estimates.",
        ]
        return "\n".join(lines)


class LLMClient:
    """One non-streaming chat completion per call; safe error mapping."""

    def __init__(self, cfg: AppConfig, secrets: Secrets) -> None:
        self._cfg = cfg
        self._model = secrets.llm_model
        self._base = secrets.llm_base_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {secrets.llm_api_key.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        self._client = httpx.AsyncClient(
            base_url=self._base, headers=self._headers, timeout=httpx.Timeout(30, read=300)
        )

    async def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """Return the assistant message dict ({content, tool_calls?}); raises LLMError."""
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": self._cfg.llm.temperature,
            "max_tokens": self._cfg.llm.max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        try:
            upstream = await self._client.post("/chat/completions", json=payload)
        except httpx.HTTPError as error:
            logger.warning("LLM provider unreachable: %s", type(error).__name__)
            raise LLMError("Model provider unavailable.") from error
        if upstream.status_code == 429:
            raise LLMError("Rate limit reached — wait a minute and try again.")
        if upstream.status_code >= 400:
            logger.warning("LLM provider error %s", upstream.status_code)
            raise LLMError("Model provider returned an error.")
        try:
            body = upstream.json()
            message = body["choices"][0]["message"]
        except Exception as error:  # noqa: BLE001 — malformed provider payload
            logger.warning("LLM provider returned an unexpected payload")
            raise LLMError("The model returned an empty answer.") from error
        return message

    async def aclose(self) -> None:
        await self._client.aclose()
