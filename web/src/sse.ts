/**
 * Incremental parser for the server's SSE stream ("data: {json}\n\n" frames).
 * Split out of main.ts so node tests can exercise it without a DOM.
 */
export interface SseState {
  buffer: string;
}

export function createSseState(): SseState {
  return { buffer: '' };
}

/** Feed a chunk; returns the complete events decoded so far. */
export function feedSse(state: SseState, chunk: string): Record<string, unknown>[] {
  state.buffer += chunk;
  const events: Record<string, unknown>[] = [];
  let idx: number;
  while ((idx = state.buffer.indexOf('\n\n')) >= 0) {
    const frame = state.buffer.slice(0, idx);
    state.buffer = state.buffer.slice(idx + 2);
    for (const line of frame.split('\n')) {
      if (!line.startsWith('data:')) continue;
      const payload = line.slice(5).trim();
      if (!payload) continue;
      try {
        const parsed = JSON.parse(payload) as Record<string, unknown>;
        if (parsed && typeof parsed === 'object' && typeof parsed.type === 'string') {
          events.push(parsed);
        }
      } catch {
        /* skip malformed frame */
      }
    }
  }
  return events;
}
