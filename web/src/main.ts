import { Agent } from './agent.js';
import { DataStore } from './db.js';
import { setAxisLabels } from './views.js';
import { type AgentEvent, Meta, StatusInfo } from './types.js';
import { Ui, applyInitialTheme } from './ui.js';

async function main(): Promise<void> {
  applyInitialTheme();
  const ui = new Ui();
  const store = new DataStore();
  const agent = new Agent(store, (event: AgentEvent) => handleEvent(event));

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
        const rendered = ui.renderViews(event.answer.views ?? [], agent.results);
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
    if (agent.busy) return;
    ui.addUser(text);
    currentBubble = ui.addAssistant();
    pendingLabels.length = 0;
    ui.setBusy(true);
    try {
      await agent.send(text);
    } catch (error) {
      ui.error(currentBubble, error instanceof Error ? error.message : String(error));
      ui.setBusy(false);
    } finally {
      currentBubble = null;
    }
  }

  ui.onSubmit((text) => void ask(text));
  ui.onExample((text) => void ask(text));
  (window as unknown as { __chat: unknown }).__chat = { store, agent }; // debugging hook

  const load = async (): Promise<void> => {
    try {
      await store.load((message, fraction) => ui.setLoadProgress(message, fraction));
      const status = await fetchStatus();
      ui.showStatus(status, store.meta);
    } catch (error) {
      ui.setLoadProgress('', undefined);
      ui.clearStatus();
      ui.setStatus({ kind: 'err', text: 'Data not loaded', title: error instanceof Error ? error.message : String(error) });
      ui.setStatus({ kind: 'info', text: 'Retry loading' }).addEventListener('click', () => void load());
    }
  };
  await load();
  if (store.labels) setAxisLabels(store.labels as unknown as Record<string, Record<string, string>>);
}

async function fetchStatus(): Promise<StatusInfo> {
  try {
    const resp = await fetch('/api/status', { cache: 'no-store' });
    return (await resp.json()) as StatusInfo & { meta?: Meta };
  } catch {
    return { version: '' };
  }
}

void main();
