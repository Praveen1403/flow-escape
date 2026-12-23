'use strict';
// The engine without Node-RED, on made-up actions and a fake network. Nothing here leaves the process.
const test = require('node:test');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const path = require('node:path');

// engine.js takes its timer when it is loaded, so the fake one goes in first. It notes each wait and returns at once.
const timers = require('node:timers/promises');
let waits = [];
timers.setTimeout = async (ms) => { waits.push(ms); };
const { create } = require('../runtime/engine.js');

const OK = ['Succeeded'];
const node = () => ({ said: [], status() {}, log() {}, warn(t) { this.said.push(t); }, error(t) { this.said.push(t); } });

// Runs actions one after the other: { name: { type, inputs, ... } }. Each runs whatever the one before it did.
async function play(actions, { settings = {}, values = {}, trigger = {}, body = {}, fetch, handlers = {} } = {}) {
  const records = {};
  let report = null;
  const engine = create({ fetch, onRecord: (r) => { records[r.name] = r; }, onEnd: (r) => { report = r; } });
  const n = node();
  const names = Object.keys(actions);
  waits = [];
  const started = engine.start(n, { payload: body }, { name: 't', type: 'Request', workflow: { name: 'f' }, settings, actions: names, ...trigger }, (key) => values[key]);
  let token = started?.[0][0];
  let before = '';
  for (const name of names) {
    if (!token) break;
    const runAfter = before ? { [before]: ['Succeeded', 'Failed', 'Skipped', 'TimedOut'] } : {};
    token = await engine.run(n, token, { name, in: null, runAfter, ...actions[name] }, handlers[name]);
    before = name;
  }
  if (token) engine.finish(n, token, { waitFor: [before] });
  return { records, report, said: n.said.join('\n') };
}
const http = (inputs, more = {}) => ({ type: 'Http', inputs: { method: 'GET', uri: 'http://127.0.0.1/x', ...inputs }, ...more });
const init = (type, value) => ({ type: 'InitializeVariable', inputs: { variables: [{ name: 'v', type, ...(value !== undefined && { value }) }] } });
const compose = (inputs) => ({ type: 'Compose', inputs });
// A fake network that gives these statuses in turn.
const answers = (...statuses) => { const seen = []; return { seen, fetch: async (url, options) => { seen.push({ url: String(url), ...options }); return new Response('{}', { status: statuses.shift() ?? 200, headers: { 'content-type': 'application/json' } }); } }; };

test('a setting without a value stops the flow, also behind an error branch', async () => {
  const settings = { S: { setting: 'FLOW_S', type: 'String', emptyAllowed: false } };
  const { records, report } = await play({ A: compose("@equals(parameters('S'), 'x')"), Catch: compose('ran') }, { settings, values: { FLOW_S: '' } });
  assert.deepEqual([report.status, Object.keys(records)], ['Failed', []]);
  assert.match(report.error, /FLOW_S is empty/);
});

test('a setting that may be empty gives empty text, whether the host has no value or an empty one', async () => {
  const settings = { S: { setting: 'FLOW_S', type: 'String', emptyAllowed: true } };
  for (const value of ['', null, undefined]) {
    const { records } = await play({ A: compose("@equals(parameters('S'), '')") }, { settings, values: { FLOW_S: value } });
    assert.equal(records.A.outputs, true, String(value));
  }
});

test('negative zero does not come in from data or arithmetic', async () => {
  const fetch = async () => new Response('{"n": -0.0}', { headers: { 'content-type': 'application/json' } });
  const { records } = await play({
    Get: http({}), Parsed: { type: 'ParseJson', inputs: { content: '{"n": -0}', schema: {} } },
    Init: init('Integer', 1), Set: { type: 'SetVariable', inputs: { name: 'v', value: '@mod(-4, 2)' } },
    Same: compose("@createArray(equals(body('Get')['n'], 0), equals(body('Parsed')['n'], 0), equals(variables('v'), 0))"),
  }, { fetch });
  assert.deepEqual(records.Same.outputs, [true, true, true]);
});

test('whole numbers that JavaScript would round stop the flow', async () => {
  const big = '{"id": 9007199254740993}';
  const fetch = async () => new Response(big, { headers: { 'content-type': 'application/json' } });
  for (const [actions, options] of [
    [{ A: http({}) }, { fetch }],
    [{ A: { type: 'ParseJson', inputs: { content: big, schema: {} } } }, {}],
    [{ A: compose(`@json('${big}')`) }, {}],
    [{ A: compose('@9007199254740993') }, {}],
    [{ A: { type: 'OpenApiConnection', inputs: {} } }, { handlers: { A: async () => JSON.parse(big) } }],
    [{ A: compose('x') }, { body: JSON.parse(big) }],
  ]) {
    const { report } = await play({ ...actions, Catch: compose('ran') }, options);
    assert.match(report.error, /too large to be exact/, JSON.stringify(actions));
    assert.deepEqual(report.actions, {});
  }
  const { records } = await play({ A: compose("@json('[9007199254740991, 1.5e300]')") });
  assert.deepEqual(records.A.outputs, [9007199254740991, 1.5e300]);
});

test('Http tries again after 408, 429 and 5xx, not after other errors', async () => {
  for (const [status, calls] of [[408, 2], [429, 2], [500, 2], [503, 2], [400, 1], [404, 1], [409, 1]]) {
    const net = answers(status, 200);
    await play({ A: http({}) }, net);
    assert.equal(net.seen.length, calls, `after ${status}`);
  }
});

// https://learn.microsoft.com/azure/logic-apps/error-exception-handling#retry-policies
test('Http waits as the retry policy says', async () => {
  const wait = async (retryPolicy) => { const net = answers(500, 500, 500, 500, 500, 500); await play({ A: http({ retryPolicy }) }, net); return [net.seen.length, waits]; };
  assert.deepEqual(await wait({ type: 'fixed', interval: 'PT30S', count: 2 }), [3, [30000, 30000]]);
  assert.deepEqual(await wait({ type: 'none' }), [1, []]);
  for (const [policy, ranges] of [
    [undefined, [[5000, 7000], [7000, 14000], [14000, 28000], [28000, 56000]]], // the documented default
    [{ type: 'exponential', interval: 'PT10S', count: 3, minimumInterval: 'PT5S', maximumInterval: 'PT15S' }, [[5000, 10000], [10000, 15000], [15000, 15000]]],
  ]) {
    const [, got] = await wait(policy);
    assert.equal(got.length, ranges.length);
    got.forEach((ms, i) => assert.ok(ms >= ranges[i][0] && ms <= ranges[i][1], `retry ${i + 1}: ${ms}`));
  }
  const { report } = await play({ A: http({ retryPolicy: { type: 'odd' } }) }, answers(200));
  assert.match(report.error, /retry policy/);
});

test('Http queries, sign-in and limits', async () => {
  const net = answers();
  await play({
    Q: http({ uri: 'http://127.0.0.1/x?a=1', queries: { b: '@add(1, 1)', c: 'x y&z' } }),
    Basic: http({ authentication: { type: 'Basic', username: 'me', password: 'pw' } }),
    Raw: http({ authentication: { type: 'Raw', value: 'Key 1' } }), None: http({ authentication: { type: 'None' } }),
  }, net);
  assert.equal(net.seen[0].url, 'http://127.0.0.1/x?a=1&b=2&c=x+y%26z');
  assert.deepEqual(net.seen.slice(1).map((s) => s.headers.get('authorization')), ['Basic bWU6cHc=', 'Key 1', null]);

  const entra = []; // the token request, then the call that uses it
  const fetch = async (url, options) => { entra.push([String(url), options]); return Response.json({ access_token: 'made-up' }); };
  await play({ A: http({ authentication: { type: 'ActiveDirectoryOAuth', tenant: 't', audience: 'aud', clientId: 'id', secret: 's' } }) }, { fetch });
  assert.equal(entra[0][0], 'https://login.microsoftonline.com/t/oauth2/token');
  assert.equal(String(entra[0][1].body), 'grant_type=client_credentials&resource=aud&client_id=id&client_secret=s');
  assert.equal(entra[1][1].headers.get('authorization'), 'Bearer made-up');

  const { report } = await play({ A: http({ authentication: { type: 'ManagedServiceIdentity' } }), Catch: compose('x') }, net);
  assert.match(report.error, /not supported/);
  assert.equal((await play({ A: http({ uri: 'file:///etc/hosts' }) }, net)).records.A.status, 'Failed');
});

test('Terminate gives the run its status and error', async () => {
  for (const status of ['Succeeded', 'Failed', 'Cancelled']) {
    const { report } = await play({ Stop: { type: 'Terminate', inputs: { runStatus: status, runError: { code: '7', message: 'enough' } } }, After: compose('x') });
    assert.deepEqual([report.status, report.error, report.actions], [status, '7: enough', { Stop: 'Succeeded' }]);
  }
});

test('Wait units', async () => {
  for (const [unit, ms] of [['Second', 1e3], ['Minute', 6e4], ['Hour', 36e5], ['Day', 864e5], ['Week', 6048e5]]) {
    await play({ W: { type: 'Wait', inputs: { interval: { count: 2, unit } } } });
    assert.deepEqual(waits, [2 * ms], unit);
  }
  for (const [interval, error] of [[{ count: 1, unit: 'Month' }, /24 days/], [{ count: 25, unit: 'Day' }, /24 days/]]) {
    const { report } = await play({ W: { type: 'Wait', inputs: { interval } }, Catch: compose('x') });
    assert.match(report.error, error);
  }
  assert.equal((await play({ W: { type: 'Wait', inputs: { interval: { count: 1, unit: 'Moon' } } } })).records.W.status, 'Failed');
});

test('an Http time limit reads days, hours, minutes and seconds', async () => {
  const real = AbortSignal.timeout;
  const limits = [];
  AbortSignal.timeout = (ms) => { limits.push(ms); return new AbortController().signal; };
  try {
    await play({ A: http({}, { limit: { timeout: 'P1DT2H3M4.5S' } }) }, answers());
    assert.equal(limits[0], 93784500);
    assert.equal((await play({ A: http({}, { limit: { timeout: '5 minutes' } }) }, answers())).records.A.status, 'Failed');
  } finally { AbortSignal.timeout = real; }
});

test('"Delay until" reads a time without a zone as UTC, wherever it runs', () => {
  const script = `
    const timers = require('node:timers/promises');
    let waited; timers.setTimeout = async (ms) => { waited = ms; };
    const engine = require('./runtime/engine.js').create();
    const n = { status() {}, log() {}, warn() {}, error() {} };
    const timestamp = new Date(Date.now() + 3600e3).toISOString().slice(0, 19);
    const [[token]] = engine.start(n, { payload: {} }, { name: 't', workflow: {}, settings: {}, actions: ['W'] }, () => '');
    engine.run(n, token, { name: 'W', type: 'Wait', in: null, runAfter: {}, inputs: { until: { timestamp } } }).then(() => console.log(waited));`;
  for (const TZ of ['America/New_York', 'Asia/Tokyo', 'UTC']) {
    const done = spawnSync(process.execPath, ['-e', script], { cwd: path.join(__dirname, '..'), env: { ...process.env, TZ }, encoding: 'utf8' });
    assert.ok(Math.abs(Number(done.stdout) - 3600e3) < 5000, `${TZ}: waited ${done.stdout}${done.stderr}`);
  }
});

test('IncrementVariable adds 1 unless told otherwise', async () => {
  const { records } = await play({
    I: init('Integer', 5), A: { type: 'IncrementVariable', inputs: { name: 'v' } }, S1: compose("@variables('v')"),
    B: { type: 'IncrementVariable', inputs: { name: 'v', value: 3 } }, S2: compose("@variables('v')"),
  });
  assert.deepEqual([records.S1.outputs, records.S2.outputs], [6, 9]);
});

test('ParseJson checks type, enum, required and items', async () => {
  const check = async (schema, content) => (await play({ P: { type: 'ParseJson', inputs: { content, schema } } })).records.P.status;
  const schema = { type: 'object', required: ['a'], properties: { a: { enum: ['x', 1, null] }, list: { type: 'array', items: { type: 'integer' } } } };
  for (const good of [{ a: 'x' }, { a: 1 }, { a: null }, { a: 'x', list: [1, 2] }]) assert.equal(await check(schema, good), 'Succeeded', JSON.stringify(good));
  for (const bad of [{ a: 'X' }, { a: 2 }, {}, { a: 'x', list: [1.5] }, { a: 'x', list: 1 }, []]) assert.equal(await check(schema, bad), 'Failed', JSON.stringify(bad));
});

// https://learn.microsoft.com/azure/logic-apps/expression-functions-reference#result
test('result() of a loop has one entry for each action, with its rounds in outputs', async () => {
  const engine = create();
  const n = node();
  const [[first]] = engine.start(n, { payload: {} }, { name: 't', workflow: {}, settings: {}, actions: ['Loop', 'A', 'B', 'R'] }, () => '');
  const run = engine.runs.get(first.flowescape.run);
  const inside = { container: 'Loop', branch: 'foreach' };
  let [token] = await engine.run(n, first, { name: 'Loop', type: 'Foreach', in: null, runAfter: {}, foreach: '@createArray(1, 0)', branches: ['foreach'] });
  for (let round = 0; round < 2; round++) {
    token = await engine.run(n, token, { name: 'A', type: 'Compose', in: inside, runAfter: {}, inputs: '@div(4, item())' });
    token = await engine.run(n, token, { name: 'B', type: 'Compose', in: inside, runAfter: { A: OK }, inputs: "@outputs('A')" });
    const out = engine.close(n, token, { container: 'Loop', waitFor: ['B'], loops: true });
    token = out[1] ?? out[0];
  }
  const seen = run.results.Loop.map(({ name, outputs, ...rest }) => [name, outputs.map((r) => [r.name, r.outputs, r.status]), rest]);
  assert.deepEqual(seen, [
    ['A', [['A', 4, 'Succeeded'], ['A', null, 'Failed']], {}],
    ['B', [['B', 4, 'Succeeded'], ['B', null, 'Skipped']], {}],
  ]);
});

test('settings are masked in errors and reports', async () => {
  const settings = { S: { setting: 'FLOW_S', type: 'String', emptyAllowed: false } };
  const { report, said } = await play({ A: compose("@int(parameters('S'))"), Stop: { type: 'Terminate', inputs: { runStatus: 'Failed', runError: { code: '1', message: "@parameters('S')" } } } },
    { settings, values: { FLOW_S: 'made-up-secret' } });
  assert.doesNotMatch(said + JSON.stringify(report), /made-up-secret/);
  assert.match(said, /\*\*\*/);
});

// ---- step.js, which runs one action for Airflow ----

function step(job) {
  const base = { nodes: {}, deliver: [], state: {}, handlers: [], settings: {}, run: 'r', startTime: '2026-01-01T00:00:00Z' };
  const done = spawnSync(process.execPath, [path.join(__dirname, '../runtime/step.js')], { input: `${JSON.stringify({ ...base, ...job })}\n`, encoding: 'utf8' });
  return done.stdout.trim().split('\n').map((line) => JSON.parse(line));
}

test('what an Airflow task saves and logs does not hold a setting, except in outputs', () => {
  const trigger = { name: 't', workflow: {}, actions: ['A'], settings: { S: { setting: 'FLOW_S', type: 'String', emptyAllowed: false } } };
  const spec = { name: 'A', type: 'Compose', in: null, runAfter: {}, inputs: "@int(parameters('S'))" };
  const lines = step({ trigger, settings: { FLOW_S: 'made-up "secret"' }, nodes: { a: ['run', spec, [['end']]] }, deliver: [['a', '']] });
  assert.equal(lines.at(-1).done.actions.A.status, 'Failed');
  assert.doesNotMatch(JSON.stringify(lines), /made-up/);

  const call = { ...spec, type: 'OpenApiConnection', inputs: { key: "@parameters('S')" }, todo: 'x' };
  const child = spawnSync(process.execPath, [path.join(__dirname, '../runtime/step.js')], { encoding: 'utf8', input: [
    { nodes: { a: ['run', call, [['end']]] }, deliver: [['a', '']], state: {}, handlers: ['A'], settings: { FLOW_S: 'made-up "secret"' }, run: 'r', startTime: '2026-01-01T00:00:00Z', trigger },
    { outputs: { ok: true } }].map((m) => `${JSON.stringify(m)}\n`).join('') });
  const { done } = JSON.parse(child.stdout.trim().split('\n').at(-1));
  assert.deepEqual([done.actions.A.outputs, done.actions.A.inputs], [{ ok: true }, null]);
});
