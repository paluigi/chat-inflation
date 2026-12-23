# chat-inflation

A dockerized website that mirrors Eurostat price statistics — HICP inflation (flash and final releases),
producer prices and import prices — and lets you **chat about them**. The backend downloads data
automatically at every release; the front end is a static single-page app that runs the analysis
**in your browser** and answers with tables and charts, each downloadable as Excel or CSV.

```
Eurostat JSON-stat + release calendar  ──►  FastAPI container                                            browser (static SPA)
   HICP  PRC_HICP_MINR / FPD / IW / CTR         ├─ ReleaseCalendar → SQLite (daily refresh)
   PPI   STS_INPP_M / STS_INPPD_M               ├─ Ingestor → parquet partitions + raw archive   ├─ DuckDB-WASM: headline HICP tables
   Import STS_INPI_M                            ├─ /api/query  read-only DuckDB SQL + guardrail   ├─ agent loop: typed tools + run_sql
   Flash history PRC_HICP_FP (≤2025)            ├─ /api/chat   LLM proxy (key stays server-side) └─ tables · charts · Excel/CSV export
                                               └─ static: SPA + hashed data bundle (/data)
```

## Quick start

```bash
cp .env.example .env        # LLM_BASE_URL, LLM_API_KEY, LLM_MODEL (+ UID/GID of the host user)
docker compose up -d --build
# open http://localhost:8095/  (first start downloads ~40 M rows from Eurostat: ~20 min)
```

The container runs as `UID:GID` from `.env` (defaults to 1000) so it can write the `./data` bind mount —
set them to `id -u`/`id -g` of the user owning the checkout. `./data` holds parquet partitions, gzipped raw
responses, SQLite state and the browser bundle. The first boot runs a full ingest; afterwards the scheduler
keeps it current (container logs show every ingest).

Without Docker: `uv sync && uv run chat-inflation serve` (build the front end first with
`cd web && npm install && npm run build`).

## What you can ask

- *"What is the latest euro area inflation, and how does it compare with Germany and France?"*
- *"Chart the euro area headline inflation rate since 2019."*
- *"How did the flash estimates for Germany compare with the final figures over the last two years?"*
- *"Which components contributed most to euro area inflation in the latest month?"*
- *"Show the annual rate of bread prices in Italy since 2022."* (full COICOP detail)
- *"What is the latest producer price inflation in France, and in the euro area?"*
- *"When is the next flash estimate released?"*

Every answer cites the reference months, flags flash estimates, and renders 1–3 views (table, line chart,
bar chart) with **Excel** / **CSV** / **SQL** buttons.

## How it works

### Data mirror (backend, Python)

| Table | Eurostat flow | Content |
|---|---|---|
| `hicp_latest` | `PRC_HICP_MINR` | HICP monthly, latest vintage, full ECOICOP ver.2 detail (≈540 items), units `RCH_A`, `RCH_M`, `I15`, `I25`, 1996→ |
| `hicp_first_release` | `PRC_HICP_FPD` + legacy `PRC_HICP_FP` | Value as first published with `release` = `FLS` (flash), `FIN` (first final), `SA20xx` (annex). Flash history before 2026 comes from the legacy dataset (`CP00` recoded to `TOTAL`) |
| `hicp_weights` | `PRC_HICP_IW` | Item weights per mille, annual |
| `hicp_contributions` | `PRC_HICP_CTR` | Eurostat's official contributions to euro-area annual inflation (pp) |
| `ppi` | `STS_INPP_M`, `STS_INPPD_M` | Producer prices, NACE Rev.2 (industry total `B-D` + sections/divisions/MIG), `market` total \| domestic, units `PCH_SM`, `PCH_PRE`, `I15`, `I21` |
| `import_prices` | `STS_INPI_M` | Import prices, CPA 2.1 (`CPA_B-D`, sections), `indic` `PRC_IMP` (+ EU / non-EU origins) |
| `*_labels`, `releases` | codelists, ICS calendar | Code → label tables and the Eurostat release calendar |

Partitions are one parquet file per geo (`data/bundle/tables/<table>/<geo>.parquet`); DuckDB reads a table
with a glob, so incremental refreshes rewrite only the partitions they touched.

**Release automation** (APScheduler, UTC):

- daily 05:30 — refresh the Eurostat ICS calendar and schedule one-shot jobs for every release in the next 60 days;
- at each release time (11:00 Brussels + 15 min) — poll every 10 min until the dataset's `updated` stamp is newer than
  the last ingest (max 6 h), then incremental ingest (re-downloads from latest period − 15 months to catch revisions) and bundle rebuild;
- daily 14:00 — safety check of all `updated` stamps;
- Sunday 03:00 — full refresh (also when the mirror is empty at boot); `RUN_ON_START` runs the check at startup.

Raw JSON-stat responses are archived gzipped under `data/raw/` for reproducibility.

### Analysis (browser)

The SPA (TypeScript, zero framework, Bootstrap 5 / Chart.js / ExcelJS from CDN) loads a ~3 MB headline
bundle (all-items, 12 divisions, ~45 analytical aggregates, weights, contributions, calendar, labels)
into **DuckDB-WASM** and runs the agent loop client-side — the server never sees the conversation except
to proxy the model. Typed tools cover common questions (`latest_inflation`, `inflation_series`,
`compare_geos`, `flash_vs_final`, `contributions` — weight share × annual rate, cross-checked against
Eurostat's official EA contributions —, `search_items`, `release_calendar`, `prices_latest`,
`prices_series`); `run_sql` runs one read-only `SELECT` locally when all its tables are in the browser,
otherwise on `/api/query` (full detail, PPI, import prices). Both sides apply the chatdb guardrail
(single statement, read-only, `LIMIT` ≤ 5000). The model's final message is JSON
(`{"summary": ..., "views": [...]}`), each view referencing a result set kept in the browser.

### API

| Endpoint | Purpose |
|---|---|
| `GET /api/status` | bundle vintage, latest reference months, next releases, ingest runs, scheduler jobs |
| `POST /api/query` `{sql}` | guarded read-only SQL over the full mirror (DuckDB) |
| `POST /api/chat` | OpenAI-compatible proxy: injects the data-aware system prompt, forces the model/limits, strips client `Authorization`, rate-limits (global 90/min, 20/min per IP), sanitises provider errors |
| `POST /api/admin/refresh` | calendar + safety refresh; only when `ADMIN_TOKEN` is set and sent as `X-Admin-Token` |
| `GET /healthz` | liveness |

## Configuration

`.env` (gitignored): `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` — any OpenAI-compatible chat endpoint
with tool calling. `config/app.toml` (committed): scope (units, NACE/CPA lists, excluded geos), schedule,
limits. Calendars match exact ICS titles (`Flash estimate inflation euro area`, `Inflation (HICP)`,
`Industrial producer prices…`, `Industrial import prices`).

```bash
uv run chat-inflation ingest [--group hicp|ppi|import_prices|all] [--incremental] [--tables a,b]
uv run chat-inflation status
uv run pytest && (cd web && npm test)
```

## Data-source facts verified live (2026-12-23)

- JSON-stat API: `https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/{flow}?format=JSON&lang=EN`;
  repeatable filters (`unit=RCH_A&unit=RCH_M`), `sinceTimePeriod`, `updated` timestamp in every response.
  Responses above ~5 MB return **HTTP 413** → HICP slices are split per unit (and any 413 falls back to per-unit slices).
  The SDMX 2.1 endpoint ignores the CSV `Accept` header (XML only).
- All-items code is `TOTAL` (ECOICOP ver.2); `EA` and `EU` are changing-composition aggregates (EA21 since 2026).
- `PRC_HICP_FPD` carries flash (`FLS`) only from 2026-01 for 25 geos; the frozen legacy `PRC_HICP_FP` holds flash
  vs final back to 1996 (real flash estimates start 2017) with legacy codes (`CP00`).
- STS price statistics: industry total is `B-D` (`B-E` and `TOTAL` have no data); MIG codes are `MIG_ING`,
  `MIG_CAG`, `MIG_DCOG`, `MIG_NDCOG`, `MIG_NRG`, `MIG_COG`; aggregates are fixed-composition (`EA21`, `EA20`, `EU27_2020`) — no `EA`.
- Release calendar ICS events are date-only; releases are published at 11:00 Brussels time.
- `at` is a reserved word in DuckDB — the releases table uses `at_utc`.
- The DuckDB-WASM reader in 1.32 is an Arrow table (`toArray()` / `toJSON()`), `conn.query()` is async.

## Security

- Provider endpoint and key exist only in the container environment; the browser never receives them (the proxy
  sanitises errors, forces the model and caps `max_tokens`, and strips any client `Authorization`).
- Both query paths are read-only by construction (browser sandbox; server guardrail + per-query connection interrupt).
- No auth by design: put the site behind your reverse proxy; `/api/chat` is rate-limited globally (provider limit) and per IP.
- No personal data is stored; conversations live in the browser tab only.

## Repository layout

```
src/chat_inflation/   config, eurostat (JSON-stat client), calendar (ICS), store (parquet + SQLite), ingest,
                      scheduler, guardrail, query (DuckDB), llm (proxy + prompt), app (FastAPI), cli
web/                  TypeScript SPA (src/ → js/), node tests
tests/                pytest suites with live-captured Eurostat fixtures
config/app.toml       committed behaviour;  .env  secrets only
Dockerfile, docker-compose.yml
```

## Change log

- 2026-12-23 — 0.1.0: first release. Eurostat mirror (HICP latest + first-released vintages incl. legacy flash
  history, weights, EA contributions, PPI total/domestic, import prices), release-calendar-driven scheduler,
  guarded DuckDB query endpoint, LLM proxy with rate limits, browser-side agent (typed tools + SQL on
  DuckDB-WASM), tables/charts with Excel and CSV export, Docker packaging, test suites.
