import { renderSummary, renderView } from './views.js';
import type { AgentEvent, Meta, QueryResult, StatusInfo, ViewSpec } from './types.js';

const EXAMPLES = [
  'What is the latest euro area inflation, and how does it compare with the EU and the largest economies?',
  'Chart the euro area headline inflation rate since 2019.',
  'How did the flash estimates for Germany compare with the final figures over the last two years?',
  'Which components contributed most to euro area inflation in the latest month?',
  'Show the annual rate of energy prices in Italy and France since 2022.',
  'Which countries had the highest food inflation in the latest month?',
  'What is the latest producer price inflation in France, and in the euro area?',
  'When is the next flash estimate released?',
];

const KIND_LABEL: Record<string, string> = {
  hicp_flash: 'HICP flash',
  hicp_final: 'HICP final',
  ppi: 'Producer prices',
  import_prices: 'Import prices',
};

export class Ui {
  private readonly log: HTMLElement;
  private readonly views: HTMLElement;
  private readonly form: HTMLFormElement;
  private readonly input: HTMLInputElement;
  private readonly send: HTMLButtonElement;
  private readonly statusPills: HTMLElement;
  private readonly examples: HTMLElement;
  private viewCounter = 0;
  private activity: HTMLElement | null = null;

  constructor() {
    this.log = required('chat-log');
    this.views = required('views');
    this.form = required('chat-form') as HTMLFormElement;
    this.input = required('chat-input') as HTMLInputElement;
    this.send = required('chat-send') as HTMLButtonElement;
    this.statusPills = required('status-pills');
    this.examples = required('examples');
    for (const text of EXAMPLES) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-sm btn-outline-secondary text-start example-btn';
      btn.textContent = text;
      this.examples.appendChild(btn);
    }
    required('clear-views').addEventListener('click', () => this.showPlaceholder());
    const themeBtn = required('theme-toggle');
    themeBtn.addEventListener('click', () => {
      const next = document.documentElement.getAttribute('data-bs-theme') === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-bs-theme', next);
      localStorage.setItem('theme', next);
    });
    this.showPlaceholder();
  }

  onExample(handler: (text: string) => void): void {
    this.examples.addEventListener('click', (e) => {
      const target = (e.target as HTMLElement).closest('.example-btn');
      if (target) handler(target.textContent ?? '');
    });
  }

  onSubmit(handler: (text: string) => void): void {
    this.form.addEventListener('submit', (e) => {
      e.preventDefault();
      const text = this.input.value.trim();
      if (!text) return;
      this.input.value = '';
      handler(text);
    });
    this.input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        this.form.requestSubmit();
      }
    });
  }

  setBusy(busy: boolean): void {
    this.send.disabled = busy;
    this.input.disabled = busy;
    this.send.textContent = busy ? 'Working…' : 'Ask';
  }

  addUser(text: string): void {
    const row = document.createElement('div');
    row.className = 'message user';
    const bubble = document.createElement('div');
    bubble.className = 'bubble';
    bubble.textContent = text;
    row.appendChild(bubble);
    this.log.appendChild(row);
    this.scrollLog();
  }

  addAssistant(): HTMLElement {
    const row = document.createElement('div');
    row.className = 'message assistant';
    const bubble = document.createElement('div');
    bubble.className = 'bubble';
    const spinner = document.createElement('div');
    spinner.className = 'spinner-border spinner-border-sm text-primary me-2';
    spinner.setAttribute('role', 'status');
    const label = document.createElement('span');
    label.className = 'thinking text-body-secondary';
    label.textContent = 'Waiting for the analyst…';
    bubble.append(spinner, label);
    row.appendChild(bubble);
    this.log.appendChild(row);
    this.activity = null;
    this.scrollLog();
    bubble.dataset.spinner = '1';
    return bubble;
  }

  setActivity(bubble: HTMLElement, events: { label: string; done?: boolean }[]): void {
    if (bubble.dataset.spinner === '1') {
      bubble.dataset.spinner = '0';
      bubble.innerHTML = '';
      const details = document.createElement('details');
      details.className = 'activity';
      details.open = true;
      const summary = document.createElement('summary');
      summary.className = 'text-body-secondary small';
      summary.textContent = 'Analyst steps';
      const list = document.createElement('ol');
      details.append(summary, list);
      bubble.appendChild(details);
      this.activity = list;
    }
    if (!this.activity) return;
    const last = events[events.length - 1];
    if (!last) return;
    const li = document.createElement('li');
    li.className = 'small';
    li.textContent = last.label;
    if (last.done) li.classList.add('done');
    this.activity.appendChild(li);
    this.scrollLog();
  }

  eventToLabel(event: AgentEvent): { label: string; done?: boolean } | null {
    if (event.type === 'step') return { label: event.label };
    if (event.type === 'tool') {
      const r = event.result;
      return {
        label: `✔ ${event.name} → ${r.error ? `error: ${r.error.slice(0, 160)}` : `${r.rows} rows (${r.elapsedMs} ms, ${r.source})`}`,
        done: !r.error,
      };
    }
    return null;
  }

  finishAssistant(bubble: HTMLElement, summary: string, viewCount: number): void {
    bubble.innerHTML = '';
    bubble.appendChild(renderSummary(summary));
    if (viewCount > 0) {
      const note = document.createElement('div');
      note.className = 'small text-body-secondary mt-2';
      note.textContent = `→ ${viewCount} table${viewCount > 1 ? 's' : ''}/chart${viewCount > 1 ? 's' : ''} in the results panel`;
      bubble.appendChild(note);
    }
    this.scrollLog();
  }

  error(bubble: HTMLElement | null, message: string): void {
    if (bubble) {
      bubble.innerHTML = '';
      const alert = document.createElement('div');
      alert.className = 'alert alert-danger mb-0';
      alert.textContent = message;
      bubble.appendChild(alert);
    } else {
      const row = document.createElement('div');
      row.className = 'message assistant';
      const alert = document.createElement('div');
      alert.className = 'alert alert-danger mb-0';
      alert.textContent = message;
      row.appendChild(alert);
      this.log.appendChild(row);
    }
    this.scrollLog();
  }

  renderViews(specs: ViewSpec[], results: Map<string, QueryResult>): number {
    this.views.querySelector('.placeholder')?.remove();
    let rendered = 0;
    for (const spec of specs) {
      const result = spec.result ? results.get(String(spec.result)) : undefined;
      if (!result) continue;
      if (result.error) {
        const warn = document.createElement('div');
        warn.className = 'alert alert-warning';
        warn.textContent = `View "${spec.title ?? ''}" could not be rendered: ${result.error}`;
        this.views.appendChild(warn);
        continue;
      }
      this.viewCounter += 1;
      const card = renderView(spec, result);
      const heading = card.querySelector('h2');
      if (heading) heading.textContent = `${this.viewCounter}. ${heading.textContent}`;
      this.views.appendChild(card);
      rendered += 1;
    }
    if (rendered) this.views.lastElementChild?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    return rendered;
  }

  showPlaceholder(): void {
    this.viewCounter = 0;
    this.views.innerHTML = '';
    const card = document.createElement('div');
    card.className = 'card placeholder text-body-secondary';
    card.innerHTML = `
      <div class="card-body">
        <h2 class="h5">Tables and charts appear here</h2>
        <p class="mb-2">Ask a question on the left. The analyst runs read-only queries on the Eurostat mirror and renders the results here — every table and chart can be downloaded as Excel or CSV.</p>
        <p class="mb-0 small">Headline HICP data is analysed in your browser (DuckDB-WASM); full COICOP detail, producer prices and import prices are queried on the server.</p>
      </div>`;
    this.views.appendChild(card);
  }

  setStatus(pill: { kind: 'info' | 'ok' | 'warn' | 'err'; text: string; title?: string }): HTMLElement {
    const span = document.createElement('span');
    span.className = `badge rounded-pill text-bg-${pill.kind === 'ok' ? 'success' : pill.kind === 'warn' ? 'warning' : pill.kind === 'err' ? 'danger' : 'secondary'}`;
    span.textContent = pill.text;
    if (pill.title) span.title = pill.title;
    this.statusPills.appendChild(span);
    return span;
  }

  clearStatus(): void {
    this.statusPills.innerHTML = '';
  }

  setLoadProgress(message: string, fraction?: number): void {
    let bar = document.getElementById('load-progress');
    if (!bar) {
      bar = document.createElement('div');
      bar.id = 'load-progress';
      bar.className = 'progress mb-2';
      bar.style.height = '6px';
      bar.innerHTML = '<div class="progress-bar progress-bar-striped progress-bar-animated" style="width:0%"></div>';
      this.statusPills.prepend(bar);
    }
    const inner = bar.firstElementChild as HTMLElement;
    inner.style.width = `${Math.round((fraction ?? 0) * 100)}%`;
    bar.title = message;
    if (fraction !== undefined && fraction >= 1) bar.remove();
  }

  showStatus(status: StatusInfo, meta: Meta | null): void {
    this.clearStatus();
    const lp = meta?.latest_periods ?? status.latest_periods;
    const latest = lp?.hicp?.latest;
    const final = lp?.hicp?.latest_final;
    this.setStatus({ kind: 'ok', text: latest ? `HICP: ${latest}${final && final !== latest ? ' (flash)' : ''}` : 'HICP: –', title: `Latest HICP reference month (latest final: ${final ?? '–'})` });
    if (lp?.ppi) this.setStatus({ kind: 'info', text: `PPI: ${lp.ppi}` });
    if (lp?.import_prices) this.setStatus({ kind: 'info', text: `Import prices: ${lp.import_prices}` });
    const next = (meta?.next_releases ?? status.next_releases ?? [])[0];
    if (next) this.setStatus({ kind: 'info', text: `Next release: ${next.day} ${KIND_LABEL[next.kind] ?? next.kind}` });
    if (meta?.generated_at) this.setStatus({ kind: 'info', text: `Mirror updated ${meta.generated_at.slice(0, 10)}`, title: meta.generated_at });
  }

  private scrollLog(): void {
    this.log.scrollTop = this.log.scrollHeight;
  }
}

export function required(id: string): HTMLElement {
  const el = document.getElementById(id);
  if (!el) throw new Error(`Missing element #${id}`);
  return el;
}

export function applyInitialTheme(): void {
  const saved = localStorage.getItem('theme');
  const preferred = saved ?? (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
  document.documentElement.setAttribute('data-bs-theme', preferred);
}
