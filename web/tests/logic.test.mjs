import test from 'node:test';
import assert from 'node:assert/strict';
import { GuardrailError, referencedTables, validateSql } from '../js/db.js';
import { parseArgs, parseFinal } from '../js/agent.js';
import { TOOLS, TOOL_DEFS, resolveGeo } from '../js/tools.js';

test('guardrail: read-only single SELECT gets a bounded LIMIT', () => {
  assert.equal(validateSql('SELECT * FROM hicp_latest'), 'SELECT * FROM hicp_latest LIMIT 1000');
  assert.equal(validateSql('select 1 limit 5000'), 'select 1 limit 5000');
  assert.equal(validateSql('select 1 LIMIT 6000'), 'select 1 LIMIT 5000');
  assert.equal(validateSql('with t as (select 1 as a) select a from t;'), 'with t as (select 1 as a) select a from t LIMIT 1000');
  assert.equal(validateSql('```sql\nSELECT 1 AS x\n```'), 'SELECT 1 AS x LIMIT 1000');
});

test('guardrail: rejects writes, multiple statements and non-selects', () => {
  for (const bad of ['DELETE FROM hicp_latest', 'DROP TABLE x', 'SELECT 1; DROP TABLE x', 'PRAGMA version', 'CREATE TABLE t (a int)', "INSERT INTO t VALUES (1)", 'UPDATE t SET a = 1', 'COPY t TO out.csv']) {
    assert.throws(() => validateSql(bad), GuardrailError, bad);
  }
  // keywords inside string literals are fine
  assert.equal(validateSql("SELECT 'delete me' AS note, 'x; y' AS s"), "SELECT 'delete me' AS note, 'x; y' AS s LIMIT 1000");
  assert.equal(validateSql('SELECT * FROM import_prices LIMIT 5'), 'SELECT * FROM import_prices LIMIT 5');
});

test('referencedTables finds FROM/JOIN targets but not sub-queries', () => {
  const tables = referencedTables("SELECT * FROM hicp_latest l JOIN hicp_first_release f ON f.item = l.item WHERE l.period IN (SELECT max(period) FROM ppi)");
  assert.deepEqual([...tables].sort(), ['hicp_first_release', 'hicp_latest', 'ppi']);
});

test('parseFinal accepts plain JSON, fenced JSON, embedded JSON and falls back to text', () => {
  const direct = parseFinal('{"summary": "Inflation is 3.7%.", "views": [{"kind": "bar", "result": "r1", "x": "geo", "series": ["value"]}]}');
  assert.equal(direct.answer.summary, 'Inflation is 3.7%.');
  assert.equal(direct.answer.views.length, 1);
  const fenced = parseFinal('Here you go:\n```json\n{"summary": "ok", "views": []}\n```');
  assert.equal(fenced.answer.summary, 'ok');
  const embedded = parseFinal('Sure! {"summary": "embedded", "views": [{"kind": "table", "result": "r2"}]} hope it helps');
  assert.equal(embedded.answer.summary, 'embedded');
  assert.equal(embedded.answer.views[0].result, 'r2');
  const text = parseFinal('Just a plain answer without JSON.');
  assert.equal(text.answer.summary, 'Just a plain answer without JSON.');
  assert.deepEqual(text.answer.views, []);
});

test('parseArgs tolerates malformed tool arguments', () => {
  assert.deepEqual(parseArgs('{"geo": "DE"}'), { geo: 'DE' });
  assert.deepEqual(parseArgs('not json'), { __raw: 'not json' });
  assert.deepEqual(parseArgs(undefined), {});
});

test('every tool has a definition, an implementation and a name match', () => {
  assert.ok(TOOL_DEFS.length >= 8);
  for (const [name, tool] of Object.entries(TOOLS)) {
    assert.equal(tool.def.function.name, name);
    assert.equal(tool.def.type, 'function');
    assert.equal(tool.def.function.parameters.type, 'object');
    assert.equal(typeof tool.run, 'function');
  }
});

test('resolveGeo maps names and codes to Eurostat geo codes', () => {
  const store = { labels: { geo: { EA: 'Euro area (EA11-1999, EA21-2026)', DE: 'Germany', FR: 'France', EU27_2020: 'European Union - 27 countries (from 2020)', EA20: 'Euro area – 20 countries (2023-2025)' } } };
  assert.equal(resolveGeo(store, 'DE'), 'DE');
  assert.equal(resolveGeo(store, 'de'), 'DE');
  assert.equal(resolveGeo(store, 'Germany'), 'DE');
  assert.equal(resolveGeo(store, 'France'), 'FR');
  assert.equal(resolveGeo(store, 'EU27_2020'), 'EU27_2020');
  assert.throws(() => resolveGeo(store, 'Euro area'), /Ambiguous/);
  assert.throws(() => resolveGeo(store, 'Atlantis'), /Unknown geo/);
});
