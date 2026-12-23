export type Row = Record<string, unknown>;

export interface ReleaseEntry {
  day: string;
  kind: 'hicp_flash' | 'hicp_final' | 'ppi' | 'import_prices' | string;
  title: string;
  at_utc: string;
}

export interface LatestPeriods {
  hicp?: { latest: string | null } | null;
  ppi?: string | null;
  import_prices?: string | null;
}

export interface StatusInfo {
  version: string;
  latest_periods?: LatestPeriods;
  dataset_updated?: Record<string, string>;
  next_releases?: { day: string; kind: string; title: string }[];
}

export interface QueryResult {
  id: string;
  sql: string;
  title: string;
  columns: string[];
  rows: Row[];
  row_count: number;
  truncated: boolean;
  elapsed_ms: number;
  error?: string;
}

export interface ViewSpec {
  title?: string;
  kind: 'table' | 'line' | 'bar' | string;
  result?: string;
  x?: string;
  series?: string[];
  limit_rows?: number;
}

export interface FinalAnswer {
  summary: string;
  views?: ViewSpec[];
}

export type AgentEvent =
  | { type: 'step'; label: string }
  | { type: 'tool'; name: string; arguments: string; result: QueryResult }
  | { type: 'final'; answer: FinalAnswer; raw: string }
  | { type: 'error'; message: string };
