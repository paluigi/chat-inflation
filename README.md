# chat-inflation

A dockerized website that mirrors Eurostat price statistics — HICP inflation (refreshed at every
flash and final release), producer prices (total, domestic and non-domestic/export markets) and
import prices — in **PostgreSQL**, and lets you **chat about them**. The front end is a static
single-page app; the analyst agent runs server-side against the mirror and answers with tables and
charts, each downloadable as Excel or CSV.

```
Eurostat JSON-stat + release calendar  ──►  FastAPI container                                            browser (static SPA)
   HICP  PRC_HICP_MINR / IW                  ├─ ReleaseCalendar → PostgreSQL (daily refresh)    ├─ chat → POST /api/agent (SSE)
   PPI   STS_INPP_M / _D_M / _ND_M           ├─ Ingestor → PostgreSQL tables + raw archive      ├─ tables · charts · Excel/CSV export
   Import STS_INPI_M                         ├─ /api/query  read-only SQL + guardrail           └─ conversation lives in the tab only
                                            ├─ /api/agent  server-side agent loop (LLM proxy)
                                            └─ static: SPA (tsc, zero framework)
```

## Quick start

```bash
cp .env.example .env        # LLM_BASE_URL/KEY/MODEL, POSTGRES_PASSWORD, UID/GID of the host user
docker compose up -d --build
# open http://localhost:8095/  (first start downloads ~35 M rows from Eurostat: ~25 min)
```

Services: `db` (postgres:17-alpine, named volume `db-data`, healthcheck, port bound to 127.0.0.1:5432
for the CLI) and `app` (FastAPI + SPA, port 8095→8000, running as `UID:GID` from `.env`). The mirror
lives entirely in PostgreSQL; `./data` holds only the gzipped raw-response archive and `scope.json`.
The first boot runs a full ingest; afterwards the scheduler keeps it current (container logs show it).

Without Docker: `uv sync`, point `DATABASE_URL` in `.env` at any PostgreSQL 15+, build the SPA
(`cd web && npm install && npm run build`), then `uv run chat-inflation serve`.

## What you can ask

- *"What is the latest euro area inflation, and how does it compare with Germany and France?"*
- *"Chart the euro area headline inflation rate since 2019."*
- *"Which components contributed most to euro area inflation in the latest month?"*
- *"Contributions to euro area inflation in 2026"* (annual, exact dual-weight decomposition)
- *"Show the annual rate of bread prices in Italy since 2022."* (full COICOP detail)
- *"What is the latest export-price inflation in France?"* (PPI non-domestic market)
- *"When is the next flash estimate released?"*

Every answer cites the reference months, flags flash estimates, and renders 1–3 views (table, line
chart, bar chart) with **Excel** / **CSV** / **SQL** buttons.

## How it works

### Data mirror (PostgreSQL)

| Table | Eurostat flow | Content |
|---|---|---|
| `hicp_latest` | `PRC_HICP_MINR` | HICP monthly, full ECOICOP ver.2 detail (≈540 items), units `RCH_A`, `RCH_M`, `I15`, `I25`, 1996→. Flash values appear at the flash release and are overwritten by finals — one table, no vintages |
| `hicp_weights` | `PRC_HICP_IW` | Item weights per mille, annual (1996→) |
| `ppi` | `STS_INPP_M`, `STS_INPPD_M`, `STS_INPPND_M` | Producer prices by `market` = total \| domestic \| non_domestic, NACE Rev.2 (industry total `B-D` + sections/divisions/MIG), `indic` = `PRC_PRR` / `PRC_PRR_DOM` / `PRC_PRR_NDOM` (+`_EU`/`_NEU` destinations) |
| `import_prices` | `STS_INPI_M` | Import prices, CPA 2.1, `indic` `PRC_IMP` (+ EU / non-EU origins) |
| `labels` | codelists | dim (geo, coicop18, unit, nace_r2, cpa2_1) → code → label |
| `releases`, `stamps`, `ingest_runs` | ICS calendar | Release calendar, dataset `updated` stamps, ingest run log |

**Release automation** (APScheduler, UTC): daily 05:30 calendar refresh; one-shot jobs at every
release time (11:00 Brussels + 15 min) that poll every 10 min until the dataset's `updated` stamp is
newer than the last ingest, then incremental ingest (re-downloads from latest period − 15 months to
catch revisions); daily 14:00 safety check; Sunday 03:00 full refresh; on-start check. Raw JSON-stat
responses are archived gzipped under `data/raw/`.

### Agent and API

The chat loop runs **on the server**: `POST /api/agent` streams SSE events (`step` / `tool` /
`final` / `error`). Typed tools execute read-only SQL on PostgreSQL — `latest_inflation`,
`inflation_series`, `compare_geos`, `contributions`, `search_items`, `release_calendar`,
`prices_latest`, `prices_series`, and `run_sql` (single guarded SELECT, sqlglot-transpiled to the
Postgres dialect, `LIMIT` ≤ 5000, `statement_timeout`). The model's final message is JSON
(`{"summary", "views"}`); result sets (capped at 500 rows) are streamed to the browser, which renders
them and never sees the provider credentials.

**Contributions** are computed, not mirrored (the `PRC_HICP_CTR` flow was dropped):

- monthly (any month): `c_i = w_i(year)/1000 × π_i` — the formula behind Eurostat's published series
  (verified against `PRC_HICP_CTR` to rounding precision before the flow was removed);
- annual: exact chain-linking decomposition on annual-average indices with the weights of **both**
  year t and t−1: `c_i = 100·[(w_i^t/1000)·Ī_i(t) − (w_i^{t−1}/1000)·Ī_i(t−1)] / Ī_A(t−1)` (the same
  dual-weight logic Eurostat's method applies to January). A SUM row is returned for the add-up check.
  Weights and index levels reach back to 1996, so contributions are computable for the whole mirror
  (annual from 1997, monthly from 1996-02).

| Endpoint | Purpose |
|---|---|
| `GET /api/status` | table summaries, latest reference months, dataset stamps, next releases, ingest runs, scheduled jobs |
| `GET /api/labels` | code → label maps for the frontend |
| `POST /api/query` `{sql}` | guarded read-only SQL over the mirror |
| `POST /api/agent` `{messages}` | SSE agent stream; rate-limited per IP (6/min) and globally (30/min) |
| `POST /api/admin/refresh` | calendar + safety refresh; only with `X-Admin-Token` = env `ADMIN_TOKEN` |
| `GET /healthz` | liveness |

## Configuration

`.env` (gitignored): `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` — any OpenAI-compatible chat endpoint
with tool calling; `POSTGRES_PASSWORD`, `DATABASE_URL`, `UID`/`GID`. `config/app.toml` (committed):
scope (units, NACE/CPA lists, markets, excluded geos), schedule, query limits, agent rate limits.

```bash
uv run chat-inflation ingest [--group hicp|ppi|import_prices|all] [--incremental] [--tables a,b]
uv run chat-inflation status
uv run pytest && (cd web && npm test)
```

Tests run against a dedicated `chat_inflation_test` database created from `DATABASE_URL`.

## Data-source facts verified live (2026-12-23)

- JSON-stat API: `https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/{flow}?format=JSON&lang=EN`;
  repeatable filters (`unit=RCH_A&unit=RCH_M`), `sinceTimePeriod`, `updated` timestamp in every response.
  Responses above ~5 MB return **HTTP 413** → HICP slices are split per unit (and any 413 falls back
  to per-unit slices). The SDMX 2.1 endpoint ignores the CSV `Accept` header (XML only).
- All-items code is `TOTAL` (ECOICOP ver.2, dim `coicop18`); `EA` and `EU` are changing-composition
  aggregates (EA21 since 2026).
- The regular `PRC_HICP_MINR` flow already contains flash estimates (then overwritten by finals) —
  the separate first-release datasets were removed from the mirror per scope change.
- STS price statistics: industry total is `B-D` (`B-E` and `TOTAL` have no data); non-domestic PPI is
  `STS_INPPND_M` with `indic_bt` = `PRC_PRR_NDOM/_EU/_NEU`; aggregates are fixed-composition
  (`EA21`, `EA20`, `EU27_2020`) — no `EA`.
- Release calendar ICS events are date-only; releases are published at 11:00 Brussels time.
- `at` is a reserved word in DuckDB — the releases table uses `at_utc`.
- psycopg uses `%s` placeholders (not `$n`); `round(double, int)` needs a `::numeric` cast; AVG over
  a double column returns `Decimal` unless cast to `float8`.

## Security

- Provider endpoint and key exist only in the container environment; the browser never receives them
  (the agent sanitises provider errors and forces the model and token caps).
- SQL access is read-only by construction (guardrail AST + read-only connection + statement timeout).
- No auth by design: put the site behind your reverse proxy; `/api/agent` is rate-limited globally
  (provider limit) and per IP.
- No personal data is stored; conversations live in the browser tab only.

## Repository layout

```
src/chat_inflation/   config, eurostat (JSON-stat client), calendar (ICS), db (PostgreSQL store),
                      ingest, scheduler, guardrail, query, agent (tools + loop), llm (client + prompt),
                      app (FastAPI), cli
web/                  TypeScript SPA (src/ → js/), node tests (SSE parsing)
tests/                pytest suites (PostgreSQL test database, live-captured Eurostat fixtures)
config/app.toml       committed behaviour;  .env  secrets only
Dockerfile, docker-compose.yml (app + postgres 17)
```

## Change log

- 2026-12-23 — 0.2.0: storage moved from parquet+SQLite to PostgreSQL (compose `db` service);
  first-release/flash history and `PRC_HICP_CTR` flows removed (flash values live in the regular
  flow; contributions computed by the agent); PPI non-domestic market added; agent moved server-side
  (`/api/agent` SSE) with contributions calculator (monthly + exact annual dual-weight); SPA slimmed
  to chat + render + export.
- 2026-12-23 — 0.1.0: first release. Eurostat mirror (HICP latest + first-released vintages incl.
  legacy flash history, weights, EA contributions, PPI total/domestic, import prices),
  release-calendar-driven scheduler, guarded DuckDB query endpoint, LLM proxy with rate limits,
  browser-side agent (typed tools + SQL on DuckDB-WASM), tables/charts with Excel and CSV export,
  Docker packaging, test suites.
