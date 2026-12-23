# PLAN — chat-inflation

Dockerized website that keeps an automatic, calendar-driven mirror of Eurostat price
statistics (HICP, PPI on three markets, import prices) in **PostgreSQL** and lets users
chat about it. The backend downloads data and runs the analyst agent; the static SPA
renders tables/charts and exports Excel.

> **v0.2 scope change (2026-12-23, user decisions):** (1) the flash/first-release flows
> (`PRC_HICP_FPD`, legacy `PRC_HICP_FP`) are gone — the regular `PRC_HICP_MINR` flow already
> contains flash values, overwritten by finals; (2) PPI adds the non-domestic flow
> (`STS_INPPND_M`, all three `indic_bt` codes); (3) the contributions flow (`PRC_HICP_CTR`) is
> no longer mirrored — the agent computes contributions (monthly = current-year weights × annual
> rate, which reproduces Eurostat's published series to rounding; annual = exact dual-weight
> decomposition on annual-average indices, verified against CTR before removal); (4) all data
> moved from parquet+SQLite to a compose-managed PostgreSQL, and the agent moved server-side
> (`POST /api/agent`, SSE) — the browser bundle/DuckDB-WASM layer was removed (user chose
> "server-side only, single store").

## Decisions (confirmed with the user)

| Topic | Decision |
|---|---|
| Frontend | Custom lightweight SPA, TypeScript compiled with `tsc`, zero framework, Bootstrap 5 + Chart.js + ExcelJS from CDN; no local data layer (v0.2) |
| Elaboration | Server-side agent: typed tools + guarded `run_sql` on PostgreSQL (v0.2; was browser DuckDB-WASM + server DuckDB) |
| Storage | PostgreSQL 17 (compose `db` service, named volume) — data tables, labels, releases, stamps, run log (v0.2; was parquet partitions + SQLite) |
| Data scope | HICP: full ECOICOP ver.2 detail, single vintage; item weights (2023→); PPI total + domestic + non-domestic; import prices. **No** first-release vintages, **no** contributions mirror |
| Tools | `contributions` calculator (monthly weight-share formula + exact annual dual-weight) replaces the CTR flow |
| Access | Public, no auth, behind NPM. Agent endpoint rate-limited: global 30/min + per-IP 6/min |
| Geos | All European geos published by Eurostat; **UK and US excluded**; `EA`/`EU` for HICP, fixed `EA21`/`EA20`/`EU27_2020` for STS |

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

## Steps (v0.2 rework — status)
1. PostgreSQL layer (`db.py`: pools, schema, subset replace, labels, state) + compose `db` service. — done
2. Ingest rewrite (per-geo subset replace + cutoff; nd PPI; flows dropped); full fresh ingest into Postgres. — done
3. Contributions formulas validated against published `PRC_HICP_CTR` (simple monthly = exact match to
   rounding; annual = exact dual-weight decomposition); calculator tool implemented. — done
4. Server-side agent (`agent.py`: tools, loop, steer, SSE) + FastAPI rewire; pytest suite on a dedicated
   `chat_inflation_test` database; node tests for the SSE parser. — done
5. SPA slimmed (chat → SSE → render → Excel/CSV); tsc + node tests green. — done
6. Docker rebuild, container E2E in a real browser, docs, push. — in progress

## Deviations from the original plan (learned while building)
- PPI also mirrors the domestic market (`STS_INPPD_M`); industry total is `B-D`, not `B-E`.
- The regular HICP flow already contains flash values → single vintage table (v0.2 decision).
- `EA`/`EU` do not exist in STS price statistics (fixed `EA21`/`EA20`/`EU27_2020`); typed STS tools map them.
- Eurostat's published contributions equal `w(year)/1000 × annual rate` for every month (verified to
  rounding); the exact January/annual decomposition needs both weight years — implemented per user spec.
- psycopg uses `%s` placeholders; `round(double,int)` needs `::numeric`; AVG returns `Decimal` unless
  cast to `float8` — all three bit the first run and are pinned in tests now.
