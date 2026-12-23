import type { QueryResult, ViewSpec } from './types.js';

declare const Chart: any;
declare const ExcelJS: any;

const PALETTE = ['#0d6efd', '#dc3545', '#198754', '#fd7e14', '#6f42c1', '#20c997', '#d63384', '#6c757d', '#0dcaf0', '#adb5bd'];

/** Code → label maps for chart axes (set by main.ts once the bundle is loaded). */
export const axisLabels: Record<string, Record<string, string>> = {};

export function setAxisLabels(labels: Record<string, Record<string, string>>): void {
  for (const [k, v] of Object.entries(labels)) axisLabels[k] = v;
}

function axisText(column: string, value: unknown): string {
  const code = String(value ?? '');
  const map = column === 'geo' ? axisLabels.geo : column === 'item' ? axisLabels.item : column === 'nace' ? axisLabels.nace : column === 'cpa' ? axisLabels.cpa : null;
  if (map && map[code]) {
    const label = map[code];
    return label.length > 28 ? label.slice(0, 27) + '…' : label;
  }
  return code;
}

export interface ViewOptions {
  title?: string;
  onExcel?: (result: QueryResult, title: string) => void;
}

function isNumeric(value: unknown): boolean {
  return typeof value === 'number' && Number.isFinite(value);
}

function formatCell(value: unknown): string {
  if (value === null || value === undefined) return '–';
  if (typeof value === 'number') {
    return Number.isInteger(value) ? String(value) : value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 3 });
  }
  return String(value);
}

function slug(title: string): string {
  return title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60) || 'export';
}

/** Download a result set as .xlsx (two sheets: Data + Info). */
export async function exportExcel(result: QueryResult, title: string): Promise<void> {
  const workbook = new ExcelJS.Workbook();
  workbook.creator = 'chat-inflation';
  workbook.created = new Date();
  const sheet = workbook.addWorksheet('Data', { views: [{ state: 'frozen', ySplit: 1 }] });
  sheet.columns = result.columns.map((c) => ({ header: c, key: c, style: { numFmt: 'General' } }));
  for (const row of result.rows) {
    const values = result.columns.map((c) => {
      const v = row[c];
      return isNumeric(v) ? (v as number) : v == null ? null : String(v);
    });
    sheet.addRow(values);
  }
  sheet.getRow(1).font = { bold: true };
  const widths: number[] = [];
  sheet.eachRow((row: any, rowIndex: number) => {
    if (rowIndex > 200) return;
    row.eachCell((cell: any, colNumber: number) => {
      widths[colNumber] = Math.max(widths[colNumber] ?? 10, Math.min(60, cell.text.length + 2));
    });
  });
  widths.forEach((w: number, i: number) => {
    sheet.getColumn(i).width = w;
  });
  const info = workbook.addWorksheet('Info');
  info.addRows([
    ['Title', title],
    ['Source', 'Eurostat (HICP / PPI / import prices) via chat-inflation mirror'],
    ['Query', result.sql],
    ['Rows', result.rowCount],
    ['Truncated at server limit', result.truncated ? 'yes' : 'no'],
    ['Executed in', result.source === 'local' ? 'browser (headline bundle)' : 'server (full mirror)'],
    ['Exported', new Date().toISOString()],
  ]);
  info.getColumn(1).font = { bold: true };
  info.getColumn(2).width = 100;
  const blob = new Blob([await workbook.xlsx.writeBuffer()], { type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' });
  download(blob, `${slug(title)}.xlsx`);
}

export function exportCsv(result: QueryResult, title: string): void {
  const escape = (v: unknown) => {
    const s = v == null ? '' : String(v);
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  const lines = [result.columns.map(escape).join(',')];
  for (const row of result.rows) lines.push(result.columns.map((c) => escape(row[c])).join(','));
  download(new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8' }), `${slug(title)}.csv`);
}

function download(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function numericColumns(result: QueryResult, exclude: string): string[] {
  const sample = result.rows.slice(0, 50);
  return result.columns.filter((c) => c !== exclude && sample.some((r) => isNumeric(r[c])));
}

function chartColors(n: number): string[] {
  const out: string[] = [];
  for (let i = 0; i < n; i++) out.push(PALETTE[i % PALETTE.length]);
  return out;
}

function isDark(): boolean {
  return document.documentElement.getAttribute('data-bs-theme') === 'dark';
}

/** Render one view (table, line or bar chart) into a card; returns the card element. */
export function renderView(spec: ViewSpec, result: QueryResult, options: ViewOptions = {}): HTMLElement {
  const card = document.createElement('section');
  card.className = 'card view-card mb-3';
  const title = spec.title || result.title || 'Result';
  const limit = Math.min(Math.max(Number(spec.limit_rows ?? 50), 1), 500);
  const header = document.createElement('div');
  header.className = 'card-header d-flex justify-content-between align-items-center gap-2';
  const heading = document.createElement('div');
  const h = document.createElement('h2');
  h.className = 'h6 mb-0';
  h.textContent = title;
  const meta = document.createElement('div');
  meta.className = 'small text-body-secondary';
  meta.textContent = `${result.rowCount.toLocaleString()} rows · ${result.source === 'local' ? 'in-browser data' : 'server mirror'} · ${result.elapsedMs} ms`;
  heading.append(h, meta);
  const buttons = document.createElement('div');
  buttons.className = 'btn-group btn-group-sm';
  const excel = document.createElement('button');
  excel.className = 'btn btn-outline-primary btn-sm';
  excel.textContent = 'Excel';
  excel.addEventListener('click', () => void exportExcel(result, title));
  const csv = document.createElement('button');
  csv.className = 'btn btn-outline-secondary btn-sm';
  csv.textContent = 'CSV';
  csv.addEventListener('click', () => exportCsv(result, title));
  const sqlBtn = document.createElement('button');
  sqlBtn.className = 'btn btn-outline-secondary btn-sm';
  sqlBtn.textContent = 'SQL';
  let sqlShown = false;
  const pre = document.createElement('pre');
  pre.className = 'sql-pre small d-none';
  pre.textContent = result.sql;
  sqlBtn.addEventListener('click', () => {
    sqlShown = !sqlShown;
    pre.classList.toggle('d-none', !sqlShown);
  });
  buttons.append(excel, csv, sqlBtn);
  header.append(heading, buttons);

  const body = document.createElement('div');
  body.className = 'card-body p-2 p-lg-3';
  const kind = String(spec.kind ?? 'table');
  if (kind === 'line' || kind === 'bar') {
    renderChart(body, spec, result, kind);
  } else {
    renderTable(body, result, limit);
  }
  card.append(header, body, pre);
  return card;
}

function renderTable(container: HTMLElement, result: QueryResult, limit: number): void {
  if (result.rowCount === 0) {
    container.innerHTML = '<p class="text-body-secondary mb-0">No rows returned.</p>';
    return;
  }
  const wrap = document.createElement('div');
  wrap.className = 'table-responsive';
  const table = document.createElement('table');
  table.className = 'table table-sm table-striped align-numeric mb-0';
  const thead = document.createElement('thead');
  const hr = document.createElement('tr');
  for (const c of result.columns) {
    const th = document.createElement('th');
    th.textContent = c;
    hr.appendChild(th);
  }
  thead.appendChild(hr);
  const tbody = document.createElement('tbody');
  const fragment = document.createDocumentFragment();
  for (const row of result.rows.slice(0, limit)) {
    const tr = document.createElement('tr');
    for (const c of result.columns) {
      const td = document.createElement('td');
      td.textContent = formatCell(row[c]);
      tr.appendChild(td);
    }
    fragment.appendChild(tr);
  }
  tbody.appendChild(fragment);
  table.append(thead, tbody);
  wrap.appendChild(table);
  container.appendChild(wrap);
  if (result.rowCount > limit) {
    const note = document.createElement('div');
    note.className = 'small text-body-secondary mt-1';
    note.textContent = `Showing ${limit} of ${result.rowCount.toLocaleString()} rows — Excel/CSV export contains all ${result.truncated ? 'returned' : ''} rows.`;
    container.appendChild(note);
  }
}

function renderChart(container: HTMLElement, spec: ViewSpec, result: QueryResult, kind: string): void {
  const rows = result.rows.slice(0, Math.min(Math.max(Number(spec.limit_rows ?? 120), 2), 1000));
  if (rows.length < 2) {
    container.innerHTML = '<p class="text-body-secondary mb-0">Not enough rows to chart.</p>';
    return;
  }
  const x = spec.x && result.columns.includes(spec.x) ? spec.x : result.columns[0];
  let series = (spec.series ?? []).filter((s) => result.columns.includes(s) && s !== x);
  if (!series.length) {
    const numeric = numericColumns(result, x);
    series = numeric.length ? numeric.slice(0, 10) : result.columns.filter((c) => c !== x).slice(0, 1);
  }
  const ordered = kind === 'line' ? [...rows].reverse() : rows; // newest-first results plot oldest→newest
  const labels = ordered.map((r) => axisText(x, r[x]));
  const colors = chartColors(series.length);
  const datasets = series.map((s, i) => ({
    label: s,
    data: ordered.map((r) => (isNumeric(r[s]) ? (r[s] as number) : null)),
    borderColor: colors[i],
    backgroundColor: kind === 'bar' ? `${colors[i]}99` : `${colors[i]}22`,
    borderWidth: kind === 'bar' ? 1 : 2,
    pointRadius: kind === 'line' ? 2 : 0,
    tension: 0.1,
    spanGaps: true,
  }));
  const canvas = document.createElement('canvas');
  canvas.className = 'view-chart';
  const height = Math.max(260, Math.min(560, 80 + labels.length * (kind === 'bar' ? 18 : 4)));
  container.style.position = 'relative';
  container.style.height = `${height}px`;
  container.appendChild(canvas);
  const gridColor = isDark() ? 'rgba(255,255,255,0.12)' : 'rgba(0,0,0,0.08)';
  const textColor = isDark() ? '#e9ecef' : '#495057';
  new Chart(canvas, {
    type: kind === 'bar' ? 'bar' : 'line',
    data: { labels, datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { position: 'bottom', labels: { color: textColor, boxWidth: 12 } },
        tooltip: { callbacks: { label: (ctx: any) => `${ctx.dataset.label}: ${formatCell(ctx.parsed.y)}` } },
      },
      scales: {
        x: { ticks: { color: textColor, maxRotation: 0, autoSkip: true }, grid: { color: gridColor } },
        y: { ticks: { color: textColor }, grid: { color: gridColor }, title: { display: false } },
      },
    },
  });
}

/** Very small markdown subset for summaries: paragraphs, bullets, bold, italic, inline code. */
export function renderSummary(text: string): HTMLElement {
  const container = document.createElement('div');
  container.className = 'summary';
  const lines = text.split(/\n+/);
  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (/^[-*•]\s+/.test(trimmed)) {
      const li = document.createElement('div');
      li.className = 'bullet';
      li.innerHTML = inline(trimmed.replace(/^[-*•]\s+/, ''));
      container.appendChild(li);
      continue;
    }
    if (/^\d+[.)]\s+/.test(trimmed)) {
      const li = document.createElement('div');
      li.className = 'bullet numbered';
      li.innerHTML = inline(trimmed);
      container.appendChild(li);
      continue;
    }
    const p = document.createElement('p');
    p.innerHTML = inline(trimmed);
    container.appendChild(p);
  }
  return container;
}

function inline(text: string): string {
  const escaped = text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  return escaped
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[\s(])\*([^*\n]+)\*/g, '$1<em>$2</em>')
    .replace(/`([^`]+)`/g, '<code>$1</code>');
}
