"""LLM proxy: the provider key never leaves the server; rate limits; data-aware system prompt.

The browser runs the agent loop (tools are executed client-side) and calls ``/api/chat``
with the conversation; the proxy injects the system prompt, forces the model and limits,
strips any ``Authorization`` from the client and streams the provider's reply back.
Provider errors are sanitised so no endpoint or key details reach the browser.
"""

import logging
import time
from collections import deque
from typing import Any

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from .config import AppConfig, Secrets

logger = logging.getLogger(__name__)

TABLE_DOCS = {
    "hicp_latest": "unit, item, geo, period, value, flag",
    "hicp_first_release": "unit, item, release, geo, period, value, flag",
    "hicp_weights": "item, geo, year, weight, flag",
    "hicp_contributions": "item, geo, period, contribution, flag",
    "ppi": "unit, market, nace, geo, period, value, flag",
    "import_prices": "unit, cpa, indic, geo, period, value, flag",
    "geo_labels": "geo, label",
    "item_labels": "item, label",
    "unit_labels": "unit, label",
    "nace_labels": "nace, label",
    "cpa_labels": "cpa, label",
    "releases": "day, kind, title, at_utc",
}

TABLE_HELP = {
    "hicp_latest": "HICP monthly, latest vintage (revised); full ECOICOP ver.2 detail. The newest "
    "month is usually the flash estimate (flag 'e').",
    "hicp_first_release": "HICP value as first published; release = FLS (flash), FIN (first final) "
    "or SA20xx (statistical annex back-data). Revision = hicp_latest - hicp_first_release.",
    "hicp_weights": "HICP item weights per mille (TOTAL = 1000), annual.",
    "hicp_contributions": "Eurostat's official contributions to euro area (EA) annual inflation, "
    "in percentage points, by item and month.",
    "ppi": "Industrial producer prices, NACE Rev.2, NSA; market = total | domestic; industry total "
    "is B-D. Geos: EA21 (euro area from 2026), EA20 (2023-2025), EU27_2020, countries — there is "
    "no 'EA'. Units PCH_SM (y/y %), PCH_PRE (m/m %), I15/I21 (index). Prefer the prices_latest / "
    "prices_series tools.",
    "import_prices": "Import prices in industry, CPA 2.1, NSA; indic PRC_IMP = total imports "
    "(PRC_IMP_EU / PRC_IMP_NEU = euro-area / non-euro-area origins). Geos as for ppi; "
    "units as for ppi.",
    "geo_labels": "geo code -> name. EA and EU are changing-composition aggregates; "
    "EA20/EA21/EU27_2020 are fixed-composition.",
    "item_labels": "COICOP (ECOICOP ver.2) code -> name, every item with data.",
    "unit_labels": "unit code -> description.",
    "nace_labels": "NACE Rev.2 code -> name.",
    "cpa_labels": "CPA 2.1 code -> name.",
    "releases": "Eurostat release calendar: day, kind, title, at (UTC).",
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


class PromptBuilder:
    """Renders the system prompt from the bundle metadata (vintages, calendar, schema)."""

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
        headline = set(meta.get("headline_items", []))
        units = labels.get("unit", {})
        geo_text = ", ".join(f"{g}={geos.get(g, g)}" for g in sorted(geos))
        unit_codes = ("RCH_A", "RCH_M", "I15", "I21", "I25", "PCH_SM", "PCH_PRE", "PC_PNT")
        unit_text = "; ".join(f"{u} = {units.get(u, u)}" for u in sorted(units) if u in unit_codes)
        item_lines = [f"- {c}: {items.get(c, c)}" for c in sorted(headline) if c in items]
        releases_text = "; ".join(f"{r['day']} {r['kind']}" for r in next_rel[:6]) or "unknown"
        lines = [
            "You are the analyst of a Eurostat price-statistics mirror. You answer questions",
            "about inflation (HICP), producer prices (PPI) and import prices for the euro area,",
            "the EU and European countries. All numbers come from the tools; never invent values.",
            f"Today is {time.strftime('%Y-%m-%d')}.",
            "",
            "## Data vintage",
            f"- HICP latest reference month: {hicp.get('latest', 'unknown')} "
            f"(latest FINAL month: {hicp.get('latest_final', 'unknown')}).",
            f"- PPI latest month: {latest.get('ppi') or 'unknown'}; "
            f"import prices latest month: {latest.get('import_prices') or 'unknown'}.",
            "- The newest HICP month is usually the FLASH estimate (flag 'e'): say so.",
            f"- Upcoming releases: {releases_text}.",
            "",
            "## Tables (DuckDB SQL). Periods are 'YYYY-MM' strings (sortable); codes are strings.",
        ]
        for table, columns in schema.items():
            lines.append(f"- {table}({columns}): {TABLE_HELP.get(table, '')}")
        lines += [
            "",
            "## Codes",
            f"- Geos: {geo_text}.",
            f"- Units: {unit_text}.",
            "- HICP headline items (TOTAL = all items):",
            *item_lines[:60],
            "- For other COICOP items, NACE or CPA codes call search_items first.",
            "",
            "## How to work",
            "1. Prefer the typed tools for common questions: latest_inflation, inflation_series,",
            "   compare_geos, flash_vs_final, contributions, release_calendar, prices_latest,",
            "   prices_series (producer / import prices).",
            "2. Use run_sql for anything else: DuckDB dialect, ONE SELECT statement, always end",
            "   with ORDER BY and LIMIT (<= 5000). Always filter ppi by nace and market, and",
            "   import_prices by cpa and indic. Canonical queries:",
            "   - detail item: SELECT period, value FROM hicp_latest WHERE item='CP0111'",
            "     AND geo='IT' AND unit='RCH_A' ORDER BY period DESC LIMIT 120",
            "   - producer prices: SELECT period, value FROM ppi WHERE nace='B-D'",
            "     AND market='total' AND unit='PCH_SM' AND geo='EA21'",
            "     ORDER BY period DESC LIMIT 24",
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


class LLMProxy:
    def __init__(self, cfg: AppConfig, secrets: Secrets, prompt: str) -> None:
        self._cfg = cfg
        self._prompt = prompt
        self._model = secrets.llm_model
        self._base = secrets.llm_base_url.rstrip("/")
        self._headers = {
            "Authorization": f"Bearer {secrets.llm_api_key.get_secret_value()}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        self._global = RateLimiter(cfg.llm.global_per_minute)
        self._per_ip: dict[str, RateLimiter] = {}
        self._client = httpx.AsyncClient(
            base_url=self._base, headers=self._headers, timeout=httpx.Timeout(30, read=300)
        )

    def set_prompt(self, prompt: str) -> None:
        self._prompt = prompt

    def _allowed(self, ip: str) -> bool:
        if not self._global.allow():
            return False
        limiter = self._per_ip.setdefault(ip, RateLimiter(self._cfg.llm.per_ip_per_minute))
        if len(self._per_ip) > 5000:
            self._per_ip.clear()
        return limiter.allow()

    def _sanitise_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        messages = [
            m for m in body.get("messages", []) if isinstance(m, dict) and m.get("role") != "system"
        ]
        max_history = self._cfg.llm.max_history_messages
        if len(messages) > max_history:
            # keep the tail but never start with an orphan tool/assistant message
            tail = messages[-max_history:]
            while tail and tail[0].get("role") in ("tool", "assistant"):
                tail = tail[1:]
            messages = tail
        try:
            max_tokens = int(body.get("max_tokens") or self._cfg.llm.max_tokens)
        except (TypeError, ValueError):
            max_tokens = self._cfg.llm.max_tokens
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": "system", "content": self._prompt}, *messages],
            "temperature": self._cfg.llm.temperature,
            "max_tokens": max(256, min(max_tokens, self._cfg.llm.max_tokens)),
            "stream": bool(body.get("stream")),
        }
        if body.get("tools"):
            payload["tools"] = body["tools"]
            payload["tool_choice"] = body.get("tool_choice", "auto")
        return payload

    async def chat(self, request: Request) -> JSONResponse | StreamingResponse:
        ip = request.client.host if request.client else "unknown"
        if not self._allowed(ip):
            return JSONResponse(
                status_code=429, content={"error": "Rate limit exceeded, try again shortly."}
            )
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"error": "Invalid JSON body."})
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return JSONResponse(status_code=422, content={"error": "messages must be a list."})
        payload = self._sanitise_payload(body)
        try:
            upstream = await self._client.post("/chat/completions", json=payload)
        except httpx.HTTPError as error:
            logger.warning("LLM provider unreachable: %s", type(error).__name__)
            return JSONResponse(status_code=502, content={"error": "Model provider unavailable."})
        if upstream.status_code >= 400:
            logger.warning("LLM provider error %s", upstream.status_code)
            return JSONResponse(
                status_code=502,
                content={
                    "error": "Model provider returned an error.",
                    "status": upstream.status_code,
                },
            )
        if not payload["stream"]:
            return JSONResponse(content=upstream.json())
        return StreamingResponse(
            upstream.aiter_bytes(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()
