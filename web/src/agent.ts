import { TOOL_DEFS, executeTool, resultForModel, type ToolContext } from './tools.js';
import type { DataStore } from './db.js';
import type { AgentEvent, ChatMessage, FinalAnswer, QueryResult, ToolCall } from './types.js';

const MAX_STEPS = 8;
const STEER_AT = 5; // after this many tool rounds, nudge the model towards a final answer
const MAX_HISTORY = 20;

/** Extract the JSON final answer from a model message (tolerates prose around it). */
export function parseFinal(content: string): { answer: FinalAnswer; raw: string } {
  const text = content.trim();
  const tryParse = (s: string): FinalAnswer | null => {
    try {
      const obj = JSON.parse(s) as unknown;
      if (obj && typeof obj === 'object' && typeof (obj as FinalAnswer).summary === 'string') {
        const a = obj as FinalAnswer;
        return { summary: a.summary, views: Array.isArray(a.views) ? a.views : [] };
      }
    } catch {
      /* not JSON */
    }
    return null;
  };
  const direct = tryParse(text);
  if (direct) return { answer: direct, raw: text };
  const fence = /```(?:json)?\s*([\s\S]*?)```/.exec(text);
  if (fence) {
    const fromFence = tryParse(fence[1].trim());
    if (fromFence) return { answer: fromFence, raw: text };
  }
  const start = text.indexOf('{');
  const end = text.lastIndexOf('}');
  if (start >= 0 && end > start) {
    const inner = tryParse(text.slice(start, end + 1));
    if (inner) return { answer: inner, raw: text };
  }
  return { answer: { summary: text, views: [] }, raw: text };
}

export function parseArgs(raw: string | undefined | null): Record<string, unknown> {
  if (!raw) return {};
  try {
    const obj = JSON.parse(raw) as unknown;
    return obj && typeof obj === 'object' ? (obj as Record<string, unknown>) : {};
  } catch {
    return { __raw: raw };
  }
}

interface ModelMessage {
  role: string;
  content: string | null;
  tool_calls?: ToolCall[];
}

interface ModelResponse {
  choices: { message: ModelMessage }[];
}

export class Agent {
  private history: ChatMessage[] = [];
  private steered = false;
  readonly results = new Map<string, QueryResult>();
  busy = false;
  readonly today: string;

  constructor(
    private readonly store: DataStore,
    private readonly emit: (event: AgentEvent) => void,
  ) {
    this.today = new Date().toISOString().slice(0, 10);
  }

  get messages(): ChatMessage[] {
    return this.history;
  }

  reset(): void {
    this.history = [];
    this.results.clear();
  }

  /** Client-side agent loop: model → tool calls (executed here) → final JSON answer. */
  async send(text: string): Promise<void> {
    if (this.busy) throw new Error('A question is already being answered.');
    this.busy = true;
    this.steered = false;
    this.history.push({ role: 'user', content: text });
    const ctx: ToolContext = { store: this.store, today: this.today };
    try {
      for (let step = 0; step < MAX_STEPS; step++) {
        this.emit({ type: 'step', label: step === 0 ? 'Analyst is thinking…' : `Step ${step + 1}…` });
        const payload = await this.chat();
        const message: ModelMessage | undefined = payload.choices?.[0]?.message;
        if (!message) throw new Error('The model returned an empty answer.');
        const calls: ToolCall[] | undefined = message.tool_calls;
        this.history.push({ role: 'assistant', content: message.content ?? null, ...(calls ? { tool_calls: calls } : {}) });
        if (!calls || !calls.length) {
          const final = parseFinal(message.content ?? '');
          this.emit({ type: 'final', answer: final.answer, raw: final.raw });
          return;
        }
        if (step >= STEER_AT && !this.steered) {
          // The model keeps calling tools: steer it towards the final answer once.
          this.steered = true;
          this.history.push({
            role: 'user',
            content:
              'Please answer now in the required JSON format using the data you already have; ' +
              'if a query failed, say so in the summary instead of retrying.',
          });
        }
        for (const call of calls) {
          this.emit({ type: 'step', label: `Running ${call.function.name}…` });
          const args = parseArgs(call.function.arguments);
          const result = await executeTool(call.function.name, args, ctx);
          this.results.set(result.id, result);
          this.emit({
            type: 'tool',
            name: call.function.name,
            arguments: call.function.arguments,
            result: { id: result.id, rows: result.rowCount, error: result.error, elapsedMs: result.elapsedMs, source: result.source },
          });
          this.history.push({
            role: 'tool',
            tool_call_id: call.id,
            name: call.function.name,
            content: JSON.stringify(resultForModel(result)),
          });
        }
      }
      this.emit({ type: 'error', message: 'The analyst needed too many steps. Try a more specific question.' });
    } finally {
      this.busy = false;
      this.trim();
    }
  }

  private trim(): void {
    if (this.history.length <= MAX_HISTORY) return;
    let tail = this.history.slice(-MAX_HISTORY);
    while (tail.length && tail[0].role !== 'user') tail = tail.slice(1);
    this.history = tail;
  }

  private async chat(): Promise<ModelResponse> {
    const response = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ messages: this.history, tools: TOOL_DEFS, tool_choice: 'auto', stream: false }),
    });
    if (response.status === 429) throw new Error('Rate limit reached — wait a minute and try again.');
    if (!response.ok) {
      let detail = `HTTP ${response.status}`;
      try {
        const body = (await response.json()) as { error?: string };
        if (body.error) detail = body.error;
      } catch {
        /* ignore */
      }
      throw new Error(`Model request failed: ${detail}`);
    }
    return (await response.json()) as ModelResponse;
  }
}
