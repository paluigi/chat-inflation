import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createSseState, feedSse } from '../js/sse.js';

test('sse: single complete frame', () => {
  const state = createSseState();
  const events = feedSse(state, 'data: {"type":"step","label":"Thinking…"}\n\n');
  assert.equal(events.length, 1);
  assert.equal(events[0].type, 'step');
  assert.equal(events[0].label, 'Thinking…');
  assert.equal(state.buffer, '');
});

test('sse: partial frames across chunks', () => {
  const state = createSseState();
  assert.equal(feedSse(state, 'data: {"type":"to').length, 0);
  const events = feedSse(state, 'ol","result":{"id":"r1"}}\n\ndata: {"type":"final","answer":{"summary":"ok"}}\n\n');
  assert.equal(events.length, 2);
  assert.equal(events[0].type, 'tool');
  assert.equal(events[1].type, 'final');
});

test('sse: malformed payloads are skipped', () => {
  const state = createSseState();
  const events = feedSse(state, 'data: not-json\n\ndata: {"type":"step"}\n\n');
  assert.equal(events.length, 1);
  assert.equal(events[0].type, 'step');
});

test('sse: non-data lines ignored', () => {
  const state = createSseState();
  const events = feedSse(state, ': keepalive\n\ndata:{"type":"step"}\n\n');
  assert.equal(events.length, 1);
  assert.equal(events[0].type, 'step');
});
