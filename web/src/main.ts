import { createSseState, feedSse } from './sse.js';
import { setAxisLabels } from './views.js';
import type { AgentEvent, QueryResult, StatusInfo } from './types.js';
import { Ui, applyInitialTheme } from './ui.js';

const MAX_HISTORY = 20;

class ChatClient {
  history: { role: string; content: string | null; tool_calls?: unknown[]; tool_call_id?: string; name?: string }[] = [];
  readonly results = new Map<string, QueryResult>();
  busy = false;

  async ask(text: string, onEvent: (event: AgentEvent) => void): Promise<void> {
    if (this.busy) throw new Error('A question is already being answered.');
    this.busy = true;
    this.history.push({ role: 'user', content: text });
    try {
      const response = await fetch('/api/agent', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ messages: this.history.slice(-MAX_HISTORY) }),
      });
      if (response.status === 429) throw new Error('Rate limit reached — wait a minute and try again.');
      if (!response.ok || !response.body) throw new Error(`Agent request failed (HTTP ${response.status}).`);
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      const state = createSseState();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        for (const event of feedSse(state, decoder.decode(value, { stream: true }))) {
          this.handle(event as AgentEvent, onEvent);
        }
      }
    } finally {
      this.trim();
      this.busy = false;
    }
  }

  private handle(event: AgentEvent, onEvent: (event: AgentEvent) => void): void {
    if (event.type === 'tool') {
      this.results.set(event.result.id, event.result);
      this.history.push({
        role: 'assistant',
        content: null,
        tool_calls: [{ id: `c_${this.history.length}_${event.name}`, type: 'function', function: { name: event.name, arguments: event.arguments } }],
      });
      this.history.push({
        role: 'tool',
        tool_call_id: `c_${this.history.length - 1}_${event.name}`,
        name: event.name,
        content: JSON.stringify({ id: event.result.id, row_count: event.result.row_count, error: event.result.error ?? null }),
      });
    } else if (event.type === 'final') {
      this.history.push({ role: 'assistant', content: event.raw });
    } else if (event.type === 'error') {
      this.history.push({ role: 'assistant', content: `Error: ${event.message}` });
    }
    onEvent(event);
  }

  private trim(): void {
    if (this.history.length <= MAX_HISTORY) return;
    let tail = this.history.slice(-MAX_HISTORY);
    while (tail.length && tail[0].role !== 'user') tail = tail.slice(1);
    this.history = tail;
  }
}

async function main(): Promise<void> {
  applyInitialTheme();
  const ui = new Ui();
  const client = new ChatClient();

  let currentBubble: HTMLElement | null = null;
  const pendingLabels: { label: string; done?: boolean }[] = [];

  function handleEvent(event: AgentEvent): void {
    if (event.type === 'step' || event.type === 'tool') {
      const label = ui.eventToLabel(event);
      if (label) {
        pendingLabels.push(label);
        if (currentBubble) ui.setActivity(currentBubble, pendingLabels);
      }
      return;
    }
    if (event.type === 'final') {
      if (currentBubble) {
        const rendered = ui.renderViews(event.answer.views ?? [], client.results);
        ui.finishAssistant(currentBubble, event.answer.summary, rendered);
      }
      ui.setBusy(false);
      return;
    }
    if (event.type === 'error') {
      ui.error(currentBubble, event.message);
      ui.setBusy(false);
    }
  }

  async function ask(text: string): Promise<void> {
    if (client.busy) return;
    ui.addUser(text);
    currentBubble = ui.addAssistant();
    pendingLabels.length = 0;
    ui.setBusy(true);
    try {
      await client.ask(text, handleEvent);
    } catch (error) {
      ui.error(currentBubble, error instanceof Error ? error.message : String(error));
      ui.setBusy(false);
    } finally {
      currentBubble = null;
    }
  }

  ui.onSubmit((text) => void ask(text));
  ui.onExample((text) => void ask(text));
  (window as unknown as { __chat: unknown }).__chat = { client }; // debugging hook

  const load = async (): Promise<void> => {
    try {
      const [status, labels] = await Promise.all([
        fetch('/api/status', { cache: 'no-store' }).then((r) => r.json() as Promise<StatusInfo>),
        fetch('/api/labels', { cache: 'no-store' }).then((r) => r.json() as Promise<Record<string, Record<string, string>>>),
      ]);
      setAxisLabels({
        geo: labels.geo ?? {},
        item: labels.coicop18 ?? {},
        unit: labels.unit ?? {},
        nace: labels.nace_r2 ?? {},
        cpa: labels.cpa2_1 ?? {},
      });
      ui.showStatus(status);
    } catch (error) {
      ui.setStatus({ kind: 'err', text: 'Mirror unreachable', title: error instanceof Error ? error.message : String(error) });
    }
  };
  await load();
}

void main();
