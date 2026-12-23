# PLAN — chat-inflation

Dockerized website that keeps an automatic, calendar-driven mirror of Eurostat price
statistics (HICP flash + final, PPI, import prices) and lets users chat about it. The
backend downloads and serves data; the static SPA elaborates in the browser.

## Decisions (confirmed with the user)

| Topic | Decision |
|---|---|
| Frontend | Custom lightweight SPA, TypeScript compiled with `tsc`, zero framework, Bootstrap 5 + Chart.js + ExcelJS + DuckDB-WASM from CDN |
| LLM elaboration | Typed tools for common questions **and** a `run_sql` tool. Common analyses run locally (DuckDB-WASM over a headline parquet bundle); full-detail / PPI / import-price SQL runs on `POST /api/query` (server DuckDB + chatdb AST guardrail) |
| Data scope | HICP: full ECOICOP ver.2 detail (latest + first-released vintages) for the server, headline set (TOTAL, 12 divisions, flash aggregates) for the browser bundle; item weights; official EA contributions; PPI (`STS_INPP_M`); import prices (`STS_INPI_M`) |
| Tools | `contributions` calculator (weights × annual rate, any geo) is a first-class tool, plus Eurostat's official EA contributions |
| Access | Public, no auth, behind NPM. LLM proxy rate-limited: global ≤100 calls/min (provider limit) + per-IP cap |
| Geos | All European geos published by Eurostat; **UK and US excluded**; `EA`/`EU` (changing composition) are the canonical aggregates |

## Verified source facts (live probes, 2026-12-23)

- JSON-stat API: `https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/{flow}?format=JSON&lang=EN&…`
  supports `geo=`, `unit=` (repeatable), `sinceTimePeriod=`, `time=`. Every response carries `updated` (dataset last update).
  The SDMX 2.1 REST endpoint ignores the CSV `Accept` header (XML only) → JSON-stat it is.
- `PRC_HICP_MINR` dims `freq.unit.coicop18.geo` + `time`; 1996-01→2026-11; all-items code `TOTAL`;
  units used: `RCH_A`, `RCH_M`, `I15`, `I25`. Attribute `OBS_FLAG` (`e` estimated, `p` provisional, `b` break…).
- `PRC_HICP_FPD` = first released data: dims `freq.unit.coicop18.release.geo`; `release ∈ {FLS flash, FIN final, SA20xx annex}`.
- `PRC_HICP_IW` weights: `freq=A`, `statinfo=IW`, `coicop18`, `geo`, `time` (year); ‰ (TOTAL = 1000).
- `PRC_HICP_CTR` contributions to EA annual inflation: `geo=EA`, `unit=PC_PNT`, `coicop18`, monthly.
- `STS_INPP_M` PPI: dims `freq.indic_bt.nace_r2.s_adj.unit.geo`; `indic_bt=PRC_PRR`, `s_adj=NSA`,
  units `PCH_SM` (y/y), `PCH_PRE` (m/m), `I15`, `I21` (index bases change over time).
- `STS_INPI_M` import prices: dims `freq.indic_bt.cpa2_1.s_adj.unit.geo`; `indic_bt=PRC_IMP` (+`PRC_IMP_EU/NEU`), `cpa2_1=CPA_*`.
- Release calendar ICS: `https://ec.europa.eu/eurostat/o/calendars/eventsIcal?theme=0&category=1` (date-only DTSTART, 11:00 CET).
  Titles: `Flash estimate inflation euro area` (flash), `Inflation (HICP)` (final),
  `Industrial producer prices, external & total` / `Industrial producer prices, domestic market` (PPI),
  `Industrial import prices` (import prices).
- LLM provider: OpenAI-compatible, tool calling + SSE work; `auto/coding:free` routes to a reasoning model
  (`nemotron-3.5-lightning-free`) → `max_tokens` generous, `reasoning` deltas dropped by the proxy.

## Architecture

```
Eurostat (JSON-stat + ICS)                 container (FastAPI, one process + APScheduler)
   │                                        ├─ ReleaseCalendar ─► SQLite calendar.db (daily refresh)
   ├─ PRC_HICP_MINR/FPD/IW/CTR              ├─ Ingestor ─► data/raw/*.json.gz (as-of archive)
   ├─ STS_INPP_M / STS_INPI_M               │             └► data/bundle/*.parquet (+ web/headline_*.parquet, manifest.json)
   └─ calendars/eventsIcal                  ├─ /api/query   DuckDB(server) over full parquet + sqlglot guardrail
                                            ├─ /api/chat    LLM proxy (key server-side, rate limits, system prompt)
browser (static SPA)                        └─ /api/status, /healthz ; static: web/ + data/bundle/web/
   ├─ DuckDB-WASM: headline tables (local typed tools + run_sql)
   ├─ run_sql auto-routes to /api/query when a table is not local
   ├─ agent loop (client): tools → result sets → final JSON {summary, views}
   └─ views: table / line / bar (+ Excel export via ExcelJS)
```

### Release automation
- Daily 05:30 UTC: refresh calendar. Weekly + first run: full ingest.
- For each calendar event (flash/final/PPI/import): job at 11:00 CET + 15 min → poll every 10 min until
  the dataset `updated` timestamp ≥ event time (max 6 h) → incremental ingest (`sinceTimePeriod` = latest stored − 15 months).
- Daily 14:00 UTC safety check on `updated`; `RUN_ON_START=1` does the same check at boot.
- All raw responses archived (`data/raw/<flow>/<slice>.json.gz`) → reproducible vintages going forward.

### Tables (DuckDB, same names local and remote unless noted)
`hicp_latest(unit,item,geo,period,value,flag)` · `hicp_first_release(unit,item,geo,period,release,value,flag)` ·
`hicp_weights(item,geo,year,weight)` · `hicp_contributions(item,geo,period,contribution)` ·
remote only: `hicp_items` (all 932 labels), `ppi(nace,geo,period,unit,value,flag)`, `import_prices(cpa,geo,period,unit,indic,value,flag)`,
`nace_labels`, `cpa_labels`; both: `geo_labels`, `releases` (calendar).

### Agent protocol
Tools: `latest_inflation`, `inflation_series`, `compare_geos`, `flash_vs_final`, `contributions`, `search_items`,
`release_calendar`, `run_sql`. Final message = JSON `{"summary": md, "views": [{"title","kind","result","x","series"|"y"}]}`;
each view references a result set produced by a tool → table / chart / Excel.

## Steps
0. Scaffold (uv, src/, config/app.toml, .env.example, Dockerfile, compose, README + changelog). — done
1. `eurostat.py` client + JSON-stat parser, `calendar.py`; pytest with live-captured fixtures. — done
2. `store.py` (parquet + SQLite) and `ingest.py` (full + incremental + web bundle); run a real full ingest. — done
   (39.8 M rows, 44 HICP geos, legacy flash backfill; Eurostat 413 limit → per-unit slices)
3. `app.py`: static, `/api/status`, `/api/query` (guardrail), `/api/chat` (proxy, limits); tests. — done
4. `scheduler.py`, CLI, Docker build + compose up; healthcheck verified. — scheduler + CLI done, Docker in progress
5. Frontend TS: layout, data load, tools, agent loop, tables/charts, Excel; `node --test` with scripted model. — done, E2E verified in a real browser
6. E2E in a real browser against the real LLM; README/CHANGELOG; commits per step. — in progress

## Deviations from the original plan (learned while building)
- PPI also mirrors the domestic market (`STS_INPPD_M`); industry total is `B-D`, not `B-E`.
- Flash history before 2026 only exists in the legacy `PRC_HICP_FP` → frozen "legacy flash" slices merged into
  `hicp_first_release` (`CP00` → `TOTAL`).
- `EA`/`EU` do not exist in STS price statistics (fixed `EA21`/`EA20`/`EU27_2020`); typed STS tools map them.
- Headline bundle includes all ~45 analytical aggregates (energy components, core measures, administered prices).
