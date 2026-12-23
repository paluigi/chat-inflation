import type { Labels, Manifest, Meta, QueryResult, ReleaseEntry, Row } from './types.js';

/** Tables materialised in the browser from the headline bundle (same names as on the server). */
export const LOCAL_TABLES = new Set([
  'hicp_latest',
  'hicp_first_release',
  'hicp_weights',
  'hicp_contributions',
  'releases',
  'geo_labels',
  'item_labels',
  'unit_labels',
]);

/** Everything the server knows about (see config/app.toml and query.py). */
export const REMOTE_TABLES = new Set([
  ...LOCAL_TABLES,
  'ppi',
  'import_prices',
  'nace_labels',
  'cpa_labels',
]);

const MAX_ROWS = 5000;
const FORBIDDEN =
  /\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|copy|attach|detach|export|import|pragma|set|use|call|install|load|values)\b/i;

export class GuardrailError extends Error {}

/** Strip SQL comments and quoted string literals so keyword checks only see real SQL. */
function stripNoise(sql: string): string {
  return sql
    .replace(/--[^\n]*/g, ' ')
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/'(?:[^']|'')*'/g, "''")
    .replace(/"[^"]*"/g, '""');
}

/** Read-only, single-statement SELECT with a bounded LIMIT (port of the server-side chatdb guardrail). */
export function validateSql(raw: string): string {
  let sql = raw.trim();
  const fence = /```[a-zA-Z]*\s*([\s\S]*?)```/.exec(sql);
  if (fence) sql = fence[1].trim();
  if (!sql) throw new GuardrailError('Empty SQL.');
  if (!/^(with|select)\b/i.test(sql)) throw new GuardrailError('Only SELECT (or WITH … SELECT) queries are allowed.');
  const noiseless = stripNoise(sql);
  const body = noiseless.replace(/;\s*$/, '');
  if (body.includes(';')) throw new GuardrailError('Exactly one SQL statement is allowed.');
  const forbidden = FORBIDDEN.exec(noiseless);
  if (forbidden) throw new GuardrailError(`Forbidden SQL construct: ${forbidden[0].toUpperCase()}. Only read-only SELECT queries are allowed.`);
  const limitMatch = /\blimit\s+(\d+)/i.exec(noiseless);
  if (!limitMatch) return `${sql.replace(/;\s*$/, '')} LIMIT ${Math.min(MAX_ROWS, 1000)}`;
  if (Number(limitMatch[1]) > MAX_ROWS) {
    return sql.replace(/\blimit\s+\d+/i, `LIMIT ${MAX_ROWS}`);
  }
  return sql;
}

/** Table names referenced by FROM/JOIN clauses (sub-query parentheses never match; CTE names excluded). */
export function referencedTables(sql: string): Set<string> {
  const tables = new Set<string>();
  const ctes = new Set<string>();
  const cteRe = /\b([a-zA-Z_][a-zA-Z0-9_]*)\s+AS\s*\(/g;
  let c: RegExpExecArray | null;
  while ((c = cteRe.exec(sql))) ctes.add(c[1].toLowerCase());
  const re = /\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_]*)/gi;
  let m: RegExpExecArray | null;
  while ((m = re.exec(sql))) {
    const name = m[1].toLowerCase();
    if (!ctes.has(name)) tables.add(name);
  }
  return tables;
}

interface DuckBundle {
  db: { registerFileBuffer(name: string, buffer: Uint8Array): void; connect(): Promise<DuckConn> };
  conn: DuckConn;
}
interface DuckReader {
  headerNames?: string[] | (() => string[]);
  getHeaderNames?: () => string[];
  toArray?: () => { toJSON(): Row }[];
  nextRow?: () => Row | null;
}

interface DuckConn {
  query(text: string): Promise<DuckReader>;
  close(): Promise<void>;
}

export class DataStore {
  readonly localTables = new Set<string>();
  manifest: Manifest | null = null;
  meta: Meta | null = null;
  labels: Labels | null = null;
  releases: ReleaseEntry[] = [];
  private duck: DuckBundle | null = null;
  private resultCounter = 0;

  get ready(): boolean {
    return this.duck !== null && this.localTables.size > 0;
  }

  async load(onProgress: (message: string, fraction?: number) => void): Promise<void> {
    onProgress('Loading data bundle…', 0);
    const manifestResp = await fetch('/data/manifest.json', { cache: 'no-store' });
    if (!manifestResp.ok) throw new Error('Data bundle not available yet (manifest.json missing).');
    this.manifest = (await manifestResp.json()) as Manifest;
    const files = this.manifest.files;
    const parquetKeys = ['headline_latest', 'headline_first_release', 'weights', 'contributions'];
    const total = parquetKeys.reduce((n, k) => n + (files[k]?.bytes ?? 0), 0);
    let loaded = 0;
    const entries: Record<string, { buffer: Uint8Array; tableName: string }> = {};
    await Promise.all(
      parquetKeys.map(async (key) => {
        const info = files[key];
        if (!info) return;
        const resp = await fetch(`/data/${info.file}`);
        if (!resp.ok) throw new Error(`Failed to download ${info.file}`);
        const buffer = new Uint8Array(await resp.arrayBuffer());
        loaded += buffer.byteLength;
        onProgress(`Downloading ${key}.parquet…`, loaded / total);
        entries[key] = { buffer, tableName: key };
      }),
    );
    const [meta, labels, releases] = await Promise.all(
      ['meta', 'labels', 'releases'].map(async (key) => {
        const info = files[key];
        if (!info) return null;
        const resp = await fetch(`/data/${info.file}`);
        return resp.ok ? resp.json() : null;
      }),
    );
    this.meta = meta as Meta | null;
    this.labels = labels as Labels | null;
    this.releases = (releases as ReleaseEntry[] | null) ?? [];

    onProgress('Starting DuckDB in the browser…', 0.95);
    this.duck = await initDuck();
    const conn = this.duck.conn;
    for (const [key, entry] of Object.entries(entries)) {
      const name = `${key}.parquet`;
      this.duck.db.registerFileBuffer(name, entry.buffer);
      const table = key === 'headline_latest' ? 'hicp_latest' : key === 'headline_first_release' ? 'hicp_first_release' : key === 'weights' ? 'hicp_weights' : 'hicp_contributions';
      await run(conn, `CREATE OR REPLACE VIEW ${table} AS SELECT * FROM read_parquet('${name}')`);
      this.localTables.add(table);
    }
    if (this.labels) {
      await run(conn, 'CREATE OR REPLACE TABLE geo_labels(geo VARCHAR, label VARCHAR)');
      await insert(conn, 'geo_labels', Object.entries(this.labels.geo ?? {}));
      await run(conn, 'CREATE OR REPLACE TABLE item_labels(item VARCHAR, label VARCHAR)');
      await insert(conn, 'item_labels', Object.entries(this.labels.item ?? {}));
      await run(conn, 'CREATE OR REPLACE TABLE unit_labels(unit VARCHAR, label VARCHAR)');
      await insert(conn, 'unit_labels', Object.entries(this.labels.unit ?? {}));
      this.localTables.add('geo_labels');
      this.localTables.add('item_labels');
      this.localTables.add('unit_labels');
    }
    await run(conn, 'CREATE OR REPLACE TABLE releases(day VARCHAR, kind VARCHAR, title VARCHAR, at_utc VARCHAR)');
    await insert(conn, 'releases', this.releases.map((r) => [r.day, r.kind, r.title, r.at]));
    this.localTables.add('releases');
    onProgress('Data ready.', 1);
  }

  /** Route a SQL statement: locally when all its tables are in the browser, otherwise to /api/query. */
  async query(rawSql: string, title = '', opts: { forceRemote?: boolean; cap?: number } = {}): Promise<QueryResult> {
    const started = performance.now();
    const id = `r${++this.resultCounter}`;
    let sql: string;
    try {
      sql = validateSql(rawSql);
    } catch (error) {
      return this._result(id, rawSql, title, [], [], 0, started, 'remote', error instanceof Error ? error.message : String(error));
    }
    const tables = referencedTables(sql);
    const unknown = [...tables].filter((t) => !REMOTE_TABLES.has(t) && !this.localTables.has(t));
    if (unknown.length) {
      return this._result(id, sql, title, [], [], 0, started, 'remote', `Unknown table(s): ${unknown.join(', ')}. Use search_items / item_labels to find codes.`);
    }
    const canRunLocally = this.ready && !opts.forceRemote && [...tables].every((t) => this.localTables.has(t));
    if (canRunLocally) {
      const local = await this.runLocal(id, sql, title, started);
      const alsoRemote = [...tables].every((t) => REMOTE_TABLES.has(t));
      // An empty local answer may simply need the full-detail mirror: retry remotely once.
      if (local.error || local.rowCount > 0 || !alsoRemote || tables.size === 0) return local;
      const remote = await this.runRemote(id, sql, title, started);
      return remote.error ? local : remote;
    }
    return this.runRemote(id, sql, title, started);
  }

  private async runLocal(id: string, sql: string, title: string, started: number): Promise<QueryResult> {
    if (!this.duck) return this._result(id, sql, title, [], [], 0, started, 'local', 'Browser database not ready.');
    try {
      const reader = await this.duck.conn.query(sql);
      const { columns, rows } = readAll(reader);
      return this._result(id, sql, title, columns, rows, rows.length, started, 'local');
    } catch (error) {
      return this._result(id, sql, title, [], [], 0, started, 'local', error instanceof Error ? error.message : String(error));
    }
  }

  private async runRemote(id: string, sql: string, title: string, started: number): Promise<QueryResult> {
    try {
      const resp = await fetch('/api/query', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sql }),
      });
      if (resp.status === 429) return this._result(id, sql, title, [], [], 0, started, 'remote', 'Rate limit exceeded, wait a moment and retry.');
      const payload = (await resp.json()) as { columns?: string[]; rows?: Row[]; row_count?: number; truncated?: boolean; error?: string };
      if (payload.error) return this._result(id, sql, title, [], [], 0, started, 'remote', payload.error);
      return this._result(id, sql, title, payload.columns ?? [], payload.rows ?? [], payload.row_count ?? 0, started, 'remote', undefined, payload.truncated);
    } catch (error) {
      return this._result(id, sql, title, [], [], 0, started, 'remote', error instanceof Error ? error.message : String(error));
    }
  }

  private _result(
    id: string,
    sql: string,
    title: string,
    columns: string[],
    rows: Row[],
    rowCount: number,
    started: number,
    source: 'local' | 'remote',
    error?: string,
    truncated = false,
  ): QueryResult {
    return { id, sql, title, columns, rows, rowCount, truncated, elapsedMs: Math.round(performance.now() - started), source, error };
  }
}

/** Materialise a duckdb-wasm result reader into plain JSON rows (BigInt → Number). */
export function readAll(reader: DuckReader): { columns: string[]; rows: Row[] } {
  const anyReader = reader as unknown as Record<string, unknown>;
  const header = anyReader.headerNames;
  let columns: string[] = Array.isArray(header) ? (header as string[]) : [];
  if (!columns.length && typeof anyReader.getHeaderNames === 'function') {
    columns = (anyReader.getHeaderNames as () => string[]).call(reader);
  }
  let rows: Row[];
  if (reader.toArray) {
    rows = reader.toArray().map((r) => r.toJSON());
  } else {
    rows = [];
    let row: Row | null = null;
    while ((row = reader.nextRow?.() ?? null) !== null) rows.push(row);
  }
  if (!columns.length && rows.length) columns = Object.keys(rows[0]);
  const safe = rows.map((r) => {
    const out: Row = {};
    for (const [k, v] of Object.entries(r)) out[k] = typeof v === 'bigint' ? Number(v) : v;
    return out;
  });
  return { columns, rows: safe };
}

async function run(conn: DuckConn, sql: string): Promise<void> {
  await conn.query(sql); // drains the result
}

async function insert(conn: DuckConn, table: string, rows: (string | number)[][]): Promise<void> {
  if (!rows.length) return;
  const values = rows.map((r) => `(${r.map((v) => `'${String(v).replace(/'/g, "''")}'`).join(', ')})`).join(', ');
  await run(conn, `INSERT INTO ${table} VALUES ${values}`);
}

async function initDuck(): Promise<DuckBundle> {
  // @ts-expect-error — ESM module served by jsDelivr, no types shipped
  const duckdb = await import('https://cdn.jsdelivr.net/npm/@duckdb/duckdb-wasm@1.32.0/+esm');
  const bundles = duckdb.getJsDelivrBundles();
  const bundle = await duckdb.selectBundle(bundles);
  const workerUrl = URL.createObjectURL(
    new Blob([`importScripts("${bundle.mainWorker}");`], { type: 'text/javascript' }),
  );
  const worker = new Worker(workerUrl);
  const logger = new duckdb.ConsoleLogger();
  const db = new duckdb.AsyncDuckDB(logger, worker);
  await db.instantiate(bundle.mainModule, bundle.pthreadWorker);
  const conn = await db.connect();
  return { db, conn } as unknown as DuckBundle;
}
