export type Row = Record<string, unknown>;

export interface Manifest {
  generated_at: string;
  files: Record<string, { file: string; bytes: number; sha256: string }>;
}

export interface ReleaseEntry {
  day: string;
  kind: 'hicp_flash' | 'hicp_final' | 'ppi' | 'import_prices' | string;
  title: string;
  at: string;
}

export interface Meta {
  generated_at: string;
  latest_periods: {
    hicp?: { latest: string | null; latest_final: string | null } | null;
    ppi?: string | null;
    import_prices?: string | null;
  };
  dataset_updated: Record<string, string>;
  tables: Record<string, { rows: number; geos?: number; min_period?: string | number | null; max_period?: string | number | null }>;
  headline_items: string[];
  next_releases: { day: string; kind: string; title: string }[];
  geo_excluded?: string[];
}

export interface Labels {
  geo: Record<string, string>;
  item: Record<string, string>;
  unit: Record<string, string>;
  nace: Record<string, string>;
  cpa: Record<string, string>;
  release: Record<string, string>;
}

export interface QueryResult {
  id: string;
  sql: string;
  title: string;
  columns: string[];
  rows: Row[];
  rowCount: number;
  truncated: boolean;
  elapsedMs: number;
  source: 'local' | 'remote';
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

export interface ToolCall {
  id: string;
  type: 'function';
  function: { name: string; arguments: string };
}

export interface ChatMessage {
  role: 'user' | 'assistant' | 'tool';
  content: string | null;
  name?: string;
  tool_calls?: ToolCall[];
  tool_call_id?: string;
}

export interface ToolFunction {
  name: string;
  description: string;
  parameters: Record<string, unknown>;
}

export interface ToolDef {
  type: 'function';
  function: ToolFunction;
}

export interface StatusInfo {
  version: string;
  generated_at?: string;
  latest_periods?: Meta['latest_periods'];
  next_releases?: { day: string; kind: string; title: string }[];
}

export type AgentEvent =
  | { type: 'step'; label: string }
  | { type: 'tool'; name: string; arguments: string; result: { id: string; rows: number; error?: string; elapsedMs: number; source: string } }
  | { type: 'final'; answer: FinalAnswer; raw: string }
  | { type: 'error'; message: string };
