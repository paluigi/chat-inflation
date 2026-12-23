import { DataStore } from './db.js';
import type { QueryResult, Row, ToolDef } from './types.js';

export interface ToolContext {
  store: DataStore;
  today: string;
}

export type ToolImpl = (args: Record<string, unknown>, ctx: ToolContext) => Promise<QueryResult>;

const DIVISIONS = ['CP01', 'CP02', 'CP03', 'CP04', 'CP05', 'CP06', 'CP07', 'CP08', 'CP09', 'CP10', 'CP11', 'CP12'];
const DEFAULT_COMPARE = ['EA', 'EU27_2020', 'DE', 'FR', 'IT', 'ES', 'NL', 'BE', 'AT', 'PL', 'PT', 'IE', 'FI', 'GR', 'LU', 'SK', 'SI', 'EE', 'LV', 'LT', 'CY', 'MT', 'HR', 'BG', 'CZ', 'DK', 'SE', 'HU', 'RO', 'NO', 'CH', 'IS'];

function q(value: unknown): string {
  return `'${String(value).replace(/'/g, "''")}'`;
}

function period(value: unknown, name: string): string {
  const s = String(value ?? '').trim();
  if (!/^\d{4}(-\d{2})?$/.test(s)) throw new Error(`${name} must look like YYYY or YYYY-MM, got "${s}"`);
  return s.length === 4 ? `${s}-01` : s;
}

function strList(value: unknown, name: string, max = 60): string[] {
  if (value === undefined || value === null || value === '') return [];
  const list = Array.isArray(value) ? value : String(value).split(',').map((s) => s.trim());
  if (!list.length || list.length > max) throw new Error(`${name}: pass at most ${max} codes`);
  return list.map((s) => String(s));
}

function num(value: unknown, name: string, fallback: number, min: number, max: number): number {
  if (value === undefined || value === null || value === '') return fallback;
  const n = Number(value);
  if (!Number.isFinite(n)) throw new Error(`${name} must be a number`);
  return Math.min(max, Math.max(min, Math.round(n)));
}

function labelOf(labels: Record<string, string> | undefined, code: string): string {
  return labels?.[code] ?? code;
}

/** Resolve a country name/code typed by the model to a Eurostat geo code. */
export function resolveGeo(store: DataStore, name: unknown): string {
  const raw = String(name ?? '').trim();
  if (!raw) throw new Error('geo is required (e.g. EA, DE, "Euro area", "Germany")');
  const labels = store.labels?.geo ?? {};
  const upper = raw.toUpperCase();
  if (upper in labels) return upper;
  const lower = raw.toLowerCase();
  const exact = Object.keys(labels).find((k) => labels[k].toLowerCase() === lower);
  if (exact) return exact;
  const hits = Object.keys(labels).filter((k) => labels[k].toLowerCase().includes(lower));
  const countryHits = hits.filter((k) => !/Euro area|European Union|EEA/.test(labels[k]));
  if (countryHits.length === 1) return countryHits[0];
  if (hits.length === 1) return hits[0];
  if (hits.length > 1) throw new Error(`Ambiguous geo "${raw}": ${hits.slice(0, 8).join(', ')}`);
  throw new Error(`Unknown geo "${raw}". Known examples: EA, EU27_2020, DE, FR, IT, ES.`);
}

function resolveItem(store: DataStore, name: unknown): string {
  const raw = String(name ?? '').trim();
  if (!raw) throw new Error('item is required (e.g. TOTAL, CP01, FOOD, NRG). Use search_items for codes.');
  const labels = store.labels?.item ?? {};
  if (raw in labels) return raw;
  const lower = raw.toLowerCase();
  const exact = Object.keys(labels).find((k) => labels[k].toLowerCase() === lower);
  if (exact) return exact;
  const hits = Object.keys(labels).filter((k) => labels[k].toLowerCase().includes(lower));
  if (hits.length === 1) return hits[0];
  throw new Error(`Unknown item "${raw}". Call search_items first; candidates: ${hits.slice(0, 6).join(', ') || 'none'}`);
}

function unit(value: unknown, fallback: string): string {
  const u = String(value ?? fallback).toUpperCase().replace('RCH_M12', 'RCH_A');
  if (!['RCH_A', 'RCH_M', 'I15', 'I25'].includes(u)) throw new Error(`unit must be one of RCH_A, RCH_M, I15, I25 (got ${u})`);
  return u;
}

// --- typed tools ---------------------------------------------------------------------------------------------

const latestInflation: ToolImpl = async (args, ctx) => {
  const geos = strList(args.geos ?? args.geo, 'geos').map((g) => resolveGeo(ctx.store, g));
  if (!geos.length) throw new Error('geos: at least one country/aggregate is required');
  const items = strList(args.items ?? args.item, 'items').map((i) => resolveItem(ctx.store, i));
  if (!items.length) items.push('TOTAL');
  const u = unit(args.unit, 'RCH_A');
  const months = num(args.months, 'months', 12, 1, 60);
  const sql = `SELECT item, geo, period, value, flag
FROM hicp_latest
WHERE geo IN (${geos.map(q).join(', ')}) AND item IN (${items.map(q).join(', ')}) AND unit = ${q(u)}
  AND period IN (SELECT DISTINCT period FROM hicp_latest WHERE unit = ${q(u)} ORDER BY period DESC LIMIT ${months})
ORDER BY item, geo, period DESC`;
  return ctx.store.query(sql, `Latest HICP ${u} — ${items.join(', ')} — ${geos.length} geos`);
};

const inflationSeries: ToolImpl = async (args, ctx) => {
  const geo = resolveGeo(ctx.store, args.geo ?? 'EA');
  const item = resolveItem(ctx.store, args.item ?? 'TOTAL');
  const u = unit(args.unit, 'RCH_A');
  const release = String(args.release ?? 'latest');
  if (!['latest', 'flash', 'first_final'].includes(release)) throw new Error('release must be latest | flash | first_final');
  const start = args.start ? period(args.start, 'start') : null;
  const end = args.end ? period(args.end, 'end') : null;
  const table = release === 'latest' ? 'hicp_latest' : 'hicp_first_release';
  const where = [`geo = ${q(geo)}`, `item = ${q(item)}`, `unit = ${q(u)}`];
  if (release !== 'latest') where.push(`release = ${q(release === 'flash' ? 'FLS' : 'FIN')}`);
  if (start) where.push(`period >= ${q(start)}`);
  if (end) where.push(`period <= ${q(end)}`);
  const sql = `SELECT period, value, flag FROM ${table} WHERE ${where.join(' AND ')} ORDER BY period DESC LIMIT 480`;
  return ctx.store.query(sql, `HICP ${u} ${release} — ${item} — ${geo}`);
};

const compareGeos: ToolImpl = async (args, ctx) => {
  const item = resolveItem(ctx.store, args.item ?? 'TOTAL');
  const u = unit(args.unit, 'RCH_A');
  const requested = strList(args.geos, 'geos').map((g) => resolveGeo(ctx.store, g));
  const geos = requested.length ? requested : DEFAULT_COMPARE;
  const p = args.period ? period(args.period, 'period') : null;
  const periodExpr = p ? q(p) : `(SELECT max(period) FROM hicp_latest WHERE item = ${q(item)} AND unit = ${q(u)} AND geo = ${q(geos[0])})`;
  const sql = `SELECT geo, period, value, flag
FROM hicp_latest
WHERE item = ${q(item)} AND unit = ${q(u)} AND period = ${periodExpr} AND geo IN (${geos.map(q).join(', ')})
ORDER BY value DESC`;
  return ctx.store.query(sql, `HICP ${u} by country — ${item}`);
};

const flashVsFinal: ToolImpl = async (args, ctx) => {
  const geo = resolveGeo(ctx.store, args.geo ?? 'EA');
  const item = resolveItem(ctx.store, args.item ?? 'TOTAL');
  const u = unit(args.unit, 'RCH_A');
  const start = args.start ? period(args.start, 'start') : null;
  const end = args.end ? period(args.end, 'end') : null;
  const where = [`f.release = 'FLS'`, `f.geo = ${q(geo)}`, `f.item = ${q(item)}`, `f.unit = ${q(u)}`];
  if (start) where.push(`f.period >= ${q(start)}`);
  if (end) where.push(`f.period <= ${q(end)}`);
  const sql = `SELECT f.period, f.value AS flash, n.value AS first_final, l.value AS latest,
       ROUND(n.value - f.value, 2) AS final_minus_flash, ROUND(l.value - n.value, 2) AS latest_minus_final
FROM hicp_first_release f
LEFT JOIN hicp_first_release n ON n.geo = f.geo AND n.item = f.item AND n.unit = f.unit AND n.period = f.period AND n.release = 'FIN'
LEFT JOIN hicp_latest l ON l.geo = f.geo AND l.item = f.item AND l.unit = f.unit AND l.period = f.period
WHERE ${where.join(' AND ')}
ORDER BY f.period DESC LIMIT 240`;
  return ctx.store.query(sql, `Flash vs final — ${item} — ${geo} (${u})`);
};

const contributions: ToolImpl = async (args, ctx) => {
  const geo = resolveGeo(ctx.store, args.geo ?? 'EA');
  const requested = strList(args.items, 'items').map((i) => resolveItem(ctx.store, i));
  const items = requested.length ? requested : DIVISIONS;
  const p = args.period ? period(args.period, 'period') : `(SELECT max(period) FROM hicp_latest WHERE geo = ${q(geo)} AND item = 'TOTAL' AND unit = 'RCH_A')`;
  const isLiteral = typeof p === 'string' && /^\d{4}-\d{2}$/.test(p);
  const periodExpr = isLiteral ? q(p) : p;
  const yearExpr = isLiteral ? Number(p.slice(0, 4)) : `CAST(substr(${periodExpr}, 1, 4) AS INTEGER)`;
  const list = items.map(q).join(', ');
  const official = geo === 'EA' ? `LEFT JOIN hicp_contributions c ON c.item = r.item AND c.period = ${periodExpr} AND c.geo = 'EA'` : '';
  const officialCol = geo === 'EA' ? `, c.contribution AS official_pp` : '';
  const sql = `WITH r AS (
  SELECT item, value AS rate FROM hicp_latest
  WHERE geo = ${q(geo)} AND unit = 'RCH_A' AND period = ${periodExpr} AND item IN (${list})
), w AS (
  SELECT item, weight FROM hicp_weights WHERE geo = ${q(geo)} AND year = ${yearExpr} AND item IN (${list})
), t AS (
  SELECT weight FROM hicp_weights WHERE geo = ${q(geo)} AND year = ${yearExpr} AND item = 'TOTAL'
)
SELECT r.item, COALESCE(i.label, r.item) AS label, r.rate AS yoy_rate, w.weight,
       ROUND(w.weight / NULLIF(t.weight, 0) * r.rate, 3) AS contribution_pp${officialCol}
FROM r JOIN w ON r.item = w.item CROSS JOIN t
LEFT JOIN item_labels i ON i.item = r.item ${official}
ORDER BY contribution_pp DESC`;
  const result = await ctx.store.query(sql, `Contributions to ${geo === 'EA' ? 'euro area' : geo} annual inflation (${isLiteral ? p : 'latest'})`);
  if (!result.error && result.rows.length) {
    const total = result.rows.reduce((acc, r) => acc + Number(r.contribution_pp ?? 0), 0);
    result.rows.push({ item: 'SUM', label: `Sum of ${items.length} components`, yoy_rate: null, weight: null, contribution_pp: Math.round(total * 1000) / 1000 });
    result.rowCount = result.rows.length;
  }
  return result;
};

const searchItems: ToolImpl = async (args, ctx) => {
  const query = String(args.query ?? '').trim();
  if (query.length < 2) throw new Error('query: at least 2 characters');
  const dataset = String(args.dataset ?? 'hicp');
  const limit = num(args.limit, 'limit', 15, 1, 40);
  const spec = dataset === 'ppi' ? ['nace_labels', 'nace'] : dataset === 'import_prices' ? ['cpa_labels', 'cpa'] : ['item_labels', 'item'];
  const table = spec[0];
  const col = spec[1];
  const like = `%${query.replace(/[%_]/g, '')}%`;
  const sql = `SELECT ${col} AS code, label FROM ${table}
WHERE lower(label) LIKE ${q(like.toLowerCase())} OR lower(${col}) LIKE ${q(like.toLowerCase())}
ORDER BY length(label), label LIMIT ${limit}`;
  return ctx.store.query(sql, `Search ${dataset} codes: "${query}"`);
};

const releaseCalendar: ToolImpl = async (args, ctx) => {
  const n = num(args.n, 'n', 8, 1, 40);
  const kind = args.kind ? String(args.kind) : null;
  const past = args.past ? num(args.past, 'past', 0, 0, 60) : 0;
  const where = past ? `day >= date '${ctx.today}' - INTERVAL ${past} DAY` : `day >= ${q(ctx.today)}`;
  const sql = `SELECT day, kind, title, at_utc FROM releases WHERE ${where}${kind ? ` AND kind = ${q(kind)}` : ''} ORDER BY day LIMIT ${n}`;
  return ctx.store.query(sql, 'Eurostat release calendar');
};

const runSql: ToolImpl = async (args, ctx) => {
  const sql = String(args.sql ?? '').trim();
  if (!sql) throw new Error('sql is required');
  return ctx.store.query(sql, String(args.title ?? 'SQL result'));
};

/** STS (producer / import prices) aggregates are fixed-composition: EA → EA21, EU → EU27_2020. */
export function stsGeo(store: DataStore, name: unknown): string {
  const raw = String(name ?? '').trim();
  const lower = raw.toLowerCase();
  if (raw === 'EA' || lower === 'euro area' || lower === 'euroarea') return 'EA21';
  if (raw === 'EU' || lower === 'eu' || lower.includes('european union')) return 'EU27_2020';
  return resolveGeo(store, raw);
}

function stsUnit(value: unknown): string {
  const u = String(value ?? 'PCH_SM').toUpperCase();
  if (!['PCH_SM', 'PCH_PRE', 'I15', 'I21'].includes(u)) throw new Error(`unit must be one of PCH_SM, PCH_PRE, I15, I21 (got ${u})`);
  return u;
}

function pricesSpec(dataset: unknown): { table: string; codeCol: string; defaultCode: string; extra: string } {
  if (dataset === 'import_prices') {
    return { table: 'import_prices', codeCol: 'cpa', defaultCode: 'CPA_B-D', extra: "AND indic = 'PRC_IMP'" };
  }
  return { table: 'ppi', codeCol: 'nace', defaultCode: 'B-D', extra: "AND market = 'total'" };
}

const pricesLatest: ToolImpl = async (args, ctx) => {
  const dataset = args.dataset === 'import_prices' ? 'import_prices' : 'ppi';
  const spec = pricesSpec(dataset);
  const geos = strList(args.geos ?? args.geo, 'geos').map((g) => stsGeo(ctx.store, g));
  if (!geos.length) geos.push('EA21', 'EU27_2020');
  const codes = strList(args.codes ?? args.code, 'codes').map((c) => String(c).toUpperCase());
  if (!codes.length) codes.push(spec.defaultCode);
  const u = stsUnit(args.unit);
  const months = num(args.months, 'months', 12, 1, 120);
  const market = args.market === 'domestic' ? 'domestic' : 'total';
  const extra = dataset === 'ppi' ? `AND market = ${q(market)}` : spec.extra;
  const sql = `SELECT geo, ${spec.codeCol}, period, value, flag
FROM ${spec.table}
WHERE ${spec.codeCol} IN (${codes.map(q).join(', ')}) AND geo IN (${geos.map(q).join(', ')}) AND unit = ${q(u)} ${extra}
  AND period IN (SELECT DISTINCT period FROM ${spec.table} WHERE unit = ${q(u)} ${extra} ORDER BY period DESC LIMIT ${months})
ORDER BY geo, ${spec.codeCol}, period DESC`;
  const label = dataset === 'ppi' ? `Producer prices (${market} market)` : 'Import prices';
  return ctx.store.query(sql, `${label} ${u} — ${codes.join(', ')} — last ${months} months`);
};

const pricesSeries: ToolImpl = async (args, ctx) => {
  const dataset = args.dataset === 'import_prices' ? 'import_prices' : 'ppi';
  const spec = pricesSpec(dataset);
  const geo = stsGeo(ctx.store, args.geo ?? 'EA');
  const codes = strList(args.codes ?? args.code, 'codes').map((c) => String(c).toUpperCase());
  if (!codes.length) codes.push(spec.defaultCode);
  const u = stsUnit(args.unit);
  const start = args.start ? period(args.start, 'start') : null;
  const end = args.end ? period(args.end, 'end') : null;
  const market = args.market === 'domestic' ? 'domestic' : 'total';
  const extra = dataset === 'ppi' ? `AND market = ${q(market)}` : spec.extra;
  const where = [`geo = ${q(geo)}`, `${spec.codeCol} IN (${codes.map(q).join(', ')})`, `unit = ${q(u)}`, extra];
  if (start) where.push(`period >= ${q(start)}`);
  if (end) where.push(`period <= ${q(end)}`);
  const sql = `SELECT ${spec.codeCol}, period, value, flag FROM ${spec.table} WHERE ${where.join(' AND ')} ORDER BY ${spec.codeCol}, period DESC LIMIT 480`;
  const label = dataset === 'ppi' ? `Producer prices (${market} market)` : 'Import prices';
  return ctx.store.query(sql, `${label} ${u} — ${geo} — ${codes.join(', ')}`);
};

export const TOOLS: Record<string, { def: ToolDef; run: ToolImpl }> = {
  latest_inflation: {
    def: {
      type: 'function',
      function: {
        name: 'latest_inflation',
        description: 'Latest HICP inflation values (default: headline TOTAL, annual rate RCH_A) for one or more countries/aggregates over the last N months. Geo codes like EA, EU27_2020, DE or names like "Germany" both work.',
        parameters: {
          type: 'object',
          properties: {
            geos: { type: 'array', items: { type: 'string' }, description: 'geo codes or names, e.g. ["EA","DE","France"]' },
            items: { type: 'array', items: { type: 'string' }, description: 'COICOP item codes (default ["TOTAL"])' },
            unit: { type: 'string', enum: ['RCH_A', 'RCH_M'], description: 'RCH_A = annual rate (default), RCH_M = monthly rate' },
            months: { type: 'integer', description: 'how many months back (default 12, max 60)' },
          },
        },
      },
    },
    run: latestInflation,
  },
  inflation_series: {
    def: {
      type: 'function',
      function: {
        name: 'inflation_series',
        description: 'Monthly time series of HICP for one geo and item. release="latest" (revised data), "flash" (estimate as first published) or "first_final" (first final value). Newest first; use start/end as YYYY-MM to bound.',
        parameters: {
          type: 'object',
          properties: {
            geo: { type: 'string' },
            item: { type: 'string', description: 'item code, default TOTAL' },
            unit: { type: 'string', enum: ['RCH_A', 'RCH_M', 'I15', 'I25'] },
            release: { type: 'string', enum: ['latest', 'flash', 'first_final'] },
            start: { type: 'string', description: 'YYYY-MM inclusive' },
            end: { type: 'string', description: 'YYYY-MM inclusive' },
          },
          required: ['geo'],
        },
      },
    },
    run: inflationSeries,
  },
  compare_geos: {
    def: {
      type: 'function',
      function: {
        name: 'compare_geos',
        description: 'Cross-country comparison of one HICP item (default headline) for one month (default: latest available), sorted from highest to lowest inflation.',
        parameters: {
          type: 'object',
          properties: {
            item: { type: 'string' },
            unit: { type: 'string', enum: ['RCH_A', 'RCH_M'] },
            period: { type: 'string', description: 'YYYY-MM (default latest)' },
            geos: { type: 'array', items: { type: 'string' }, description: 'default: EA, EU27_2020 and all European countries' },
          },
        },
      },
    },
    run: compareGeos,
  },
  flash_vs_final: {
    def: {
      type: 'function',
      function: {
        name: 'flash_vs_final',
        description: 'Flash estimate vs first final vs latest HICP value for one geo/item (annual rate). Columns: flash, first_final, latest, final_minus_flash (positive = final higher than flash), latest_minus_final. Newest first. Flash history starts 2017; before 2026 only EA, EU aggregates and member states have flash rows.',
        parameters: {
          type: 'object',
          properties: {
            geo: { type: 'string', description: 'default EA' },
            item: { type: 'string', description: 'default TOTAL' },
            unit: { type: 'string', enum: ['RCH_A', 'RCH_M'] },
            start: { type: 'string' },
            end: { type: 'string' },
          },
        },
      },
    },
    run: flashVsFinal,
  },
  contributions: {
    def: {
      type: 'function',
      function: {
        name: 'contributions',
        description: 'Contributions of COICOP components to the annual inflation rate of a geo (percentage points), computed as weight share × annual rate using Eurostat item weights of the reference year. Default: the 12 divisions for the latest month. For EA the official Eurostat contribution is added (official_pp).',
        parameters: {
          type: 'object',
          properties: {
            geo: { type: 'string', description: 'default EA' },
            items: { type: 'array', items: { type: 'string' }, description: 'component item codes (default CP01..CP12); use children of a group for sub-contributions' },
            period: { type: 'string', description: 'YYYY-MM (default latest)' },
          },
        },
      },
    },
    run: contributions,
  },
  search_items: {
    def: {
      type: 'function',
      function: {
        name: 'search_items',
        description: 'Find COICOP item codes (dataset hicp), NACE codes for producer prices (ppi) or CPA codes for import prices (import_prices) by label text. Use before querying detail items.',
        parameters: {
          type: 'object',
          properties: {
            query: { type: 'string', description: 'text to search in the label, e.g. "bread", "energy", "food"' },
            dataset: { type: 'string', enum: ['hicp', 'ppi', 'import_prices'] },
            limit: { type: 'integer' },
          },
          required: ['query'],
        },
      },
    },
    run: searchItems,
  },
  release_calendar: {
    def: {
      type: 'function',
      function: {
        name: 'release_calendar',
        description: 'Upcoming (or recent, with past=N days) Eurostat releases: HICP flash (hicp_flash), HICP final (hicp_final), producer prices (ppi), import prices (import_prices).',
        parameters: {
          type: 'object',
          properties: { n: { type: 'integer' }, kind: { type: 'string' }, past: { type: 'integer' } },
        },
      },
    },
    run: releaseCalendar,
  },
  run_sql: {
    def: {
      type: 'function',
      function: {
        name: 'run_sql',
        description: 'Run one read-only DuckDB SELECT over the tables (headline HICP tables locally, full detail, PPI and import prices on the server). Always ORDER BY and LIMIT (<= 5000).',
        parameters: {
          type: 'object',
          properties: { sql: { type: 'string' }, title: { type: 'string', description: 'short title for the result table' } },
          required: ['sql'],
        },
      },
    },
    run: runSql,
  },
  prices_latest: {
    def: {
      type: 'function',
      function: {
        name: 'prices_latest',
        description: 'Latest producer prices (dataset "ppi", NACE codes, default B-D = industry total; market total|domestic) or import prices (dataset "import_prices", CPA codes, default CPA_B-D). Annual rate PCH_SM by default (PCH_PRE = monthly, I15/I21 = index). Note: euro area = EA21 (from 2026; EA20 for 2023-2025), EU = EU27_2020.',
        parameters: {
          type: 'object',
          properties: {
            dataset: { type: 'string', enum: ['ppi', 'import_prices'] },
            geos: { type: 'array', items: { type: 'string' }, description: 'default ["EA21","EU27_2020"]; country codes or names' },
            codes: { type: 'array', items: { type: 'string' }, description: 'NACE (ppi) or CPA (import_prices) codes; default industry total' },
            unit: { type: 'string', enum: ['PCH_SM', 'PCH_PRE', 'I15', 'I21'] },
            months: { type: 'integer', description: 'months back (default 12)' },
            market: { type: 'string', enum: ['total', 'domestic'], description: 'ppi only' },
          },
        },
      },
    },
    run: pricesLatest,
  },
  prices_series: {
    def: {
      type: 'function',
      function: {
        name: 'prices_series',
        description: 'Monthly series of producer prices (dataset "ppi") or import prices (dataset "import_prices") for one geo and NACE/CPA codes (default industry total B-D / CPA_B-D). Newest first; bound with start/end YYYY-MM.',
        parameters: {
          type: 'object',
          properties: {
            dataset: { type: 'string', enum: ['ppi', 'import_prices'] },
            geo: { type: 'string', description: 'default EA21 ("euro area" also works)' },
            codes: { type: 'array', items: { type: 'string' } },
            unit: { type: 'string', enum: ['PCH_SM', 'PCH_PRE', 'I15', 'I21'] },
            market: { type: 'string', enum: ['total', 'domestic'] },
            start: { type: 'string' },
            end: { type: 'string' },
          },
        },
      },
    },
    run: pricesSeries,
  },
};

export const TOOL_DEFS: ToolDef[] = Object.values(TOOLS).map((t) => t.def);

export async function executeTool(name: string, args: Record<string, unknown>, ctx: ToolContext): Promise<QueryResult> {
  const tool = TOOLS[name];
  const fail = (message: string): QueryResult => ({
    id: `r${Math.floor(Math.random() * 1e6)}`,
    sql: '',
    title: name,
    columns: [],
    rows: [],
    rowCount: 0,
    truncated: false,
    elapsedMs: 0,
    source: 'remote',
    error: message,
  });
  if (!tool) return fail(`Unknown tool ${name}`);
  try {
    return await tool.run(args, ctx);
  } catch (error) {
    return fail(error instanceof Error ? error.message : String(error));
  }
}

/** Compact form sent back to the model (full rows stay in the browser). */
export function resultForModel(result: QueryResult, preview = 25): Row {
  if (result.error) return { id: result.id, error: result.error };
  return {
    id: result.id,
    columns: result.columns,
    row_count: result.rowCount,
    truncated: result.truncated,
    rows: result.rows.slice(0, preview).map((r) => result.columns.map((c) => r[c])),
    elapsed_ms: result.elapsedMs,
  };
}

export function labelOfGeo(store: DataStore, code: string): string {
  return labelOf(store.labels?.geo, code);
}
