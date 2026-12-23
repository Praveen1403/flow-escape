'use strict';
// Runs converted flows inside Node-RED. Each action is one Function node that calls run(); the wires are the
// flow. A node always passes a token on, even when its action is skipped or failed, so every node gets one token
// from each node it waits for and joins cannot hang. All state is kept here per run, never in the message.
// Matches documented behaviour:
//   https://learn.microsoft.com/azure/logic-apps/error-exception-handling
//   https://learn.microsoft.com/azure/logic-apps/logic-apps-workflow-actions-triggers

const { randomUUID } = require('node:crypto');
const { setTimeout: sleep } = require('node:timers/promises');
const { evaluate, readJson, copyExact, ExpressionError } = require('./expressions.js');
const time = require('./datetime.js');

const MAX_TIMER_MS = 2 ** 31 - 1; // a longer setTimeout fires at once
const HTTP_TIMEOUT_MS = 120000;
const OPERATORS = new Set(['equals', 'greater', 'greaterOrEquals', 'less', 'lessOrEquals', 'contains', 'startsWith', 'endsWith']);

// The converter could not finish this part. It stops the run and no "run after failed" branch can catch it.
class Unfinished extends Error {}
class ActionFailed extends Error {
  constructor(message, details = {}) {
    super(message);
    Object.assign(this, details); // status, outputs, code
  }
}
const isUnfinished = (error) => error instanceof Unfinished || (error instanceof ExpressionError && error.kind === 'unsupported');
const fail = (message, details) => { throw new ActionFailed(message, details); };

// Function nodes run in their own context, where even {} has another prototype and compares as different.
// Data from outside goes through copyExact as well.
const plain = (value) => (value === undefined ? null : JSON.parse(JSON.stringify(value)));
const dict = () => Object.create(null); // so an action called "__proto__" is just a name
const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const now = () => new Date().toISOString();

// ---- Evaluating inputs ----

function resolve(value, ctx) {
  if (typeof value === 'string') return evaluate(value, ctx);
  if (Array.isArray(value)) return value.map((item) => resolve(item, ctx));
  if (!isObject(value)) return value;
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key.includes('@') ? String(evaluate(key, ctx)) : key, resolve(item, ctx)]));
}

function condition(rule, ctx) {
  if (typeof rule === 'boolean') return rule;
  if (typeof rule === 'string') {
    const value = evaluate(rule, ctx);
    return typeof value === 'boolean' ? value : fail('the condition did not give true or false');
  }
  const [[operator, operands] = [], ...more] = Object.entries(rule ?? {});
  if (!operator || more.length) fail('a condition needs exactly one operator');
  if (operator === 'and' || operator === 'or') {
    const values = operands.map((item) => condition(item, ctx)); // all of them, as and() and or() do
    return operator === 'and' ? values.every(Boolean) : values.some(Boolean);
  }
  if (operator === 'not') return !condition(Array.isArray(operands) ? operands[0] : operands, ctx);
  if (!OPERATORS.has(operator)) throw new Unfinished(`the condition operator "${operator}" is not supported`);
  const [a, b] = resolve(operands, ctx);
  return evaluate(`@${operator}(variables('a'), variables('b'))`, { variables: { a: a ?? null, b: b ?? null } });
}

const TYPES = {
  string: (v) => typeof v === 'string',
  number: (v) => typeof v === 'number',
  integer: Number.isInteger,
  float: (v) => typeof v === 'number',
  boolean: (v) => typeof v === 'boolean',
  array: Array.isArray,
  object: isObject,
  null: (v) => v === null,
};
const describe = (v) => (v === null ? 'null' : Array.isArray(v) ? 'array' : typeof v);

// shortcut: checks type, enum, required, properties and items only, the worklist names any other keyword
function checkSchema(schema, value, path = 'content') {
  if (!isObject(schema)) return;
  const types = [schema.type ?? []].flat();
  if (types.length && !types.some((type) => TYPES[type]?.(value))) fail(`${path}: expected ${types.join(' or ')} but got ${describe(value)}`);
  if (schema.enum && !schema.enum.some((item) => JSON.stringify(item) === JSON.stringify(value))) fail(`${path}: is not one of the allowed values`);
  if (isObject(value)) {
    for (const key of schema.required ?? []) if (!Object.hasOwn(value, key)) fail(`${path}: "${key}" is missing`);
    for (const [key, child] of Object.entries(schema.properties ?? {})) if (Object.hasOwn(value, key)) checkSchema(child, value[key], `${path}.${key}`);
  }
  if (Array.isArray(value) && isObject(schema.items)) value.forEach((item, i) => checkSchema(schema.items, item, `${path}[${i}]`));
}

// ---- Variables ----

function store(variable, value) {
  if (value !== null && !TYPES[variable.type](value)) fail(`a variable of type ${variable.type} cannot hold a value of type ${describe(value)}`);
  variable.value = value;
}
const variable = (run, name) => run.variables[name] ?? fail(`the variable "${name}" is not initialized`);

function add(run, { name, value = 1 }) {
  const target = variable(run, name);
  if (!['integer', 'float'].includes(target.type)) fail(`only integer and float variables can be incremented, not ${target.type}`);
  store(target, evaluate("@add(variables('a'), variables('b'))", { variables: { a: target.value, b: value } }));
}
function append(run, { name, value }, type) {
  const target = variable(run, name);
  if (target.type !== type) fail(`the variable is of type ${target.type}, not ${type}`);
  store(target, type === 'array' ? [...(target.value ?? []), value]
    : evaluate("@concat(variables('a'), variables('b'))", { variables: { a: target.value, b: value } }));
}

// ---- Time ----

const UNIT_MS = { second: 1e3, minute: 6e4, hour: 36e5, day: 864e5, week: 6048e5, month: 2419e6 }; // a month is always too long to wait
function waitMs({ interval, until }) {
  // A time without a zone is UTC, as documented for "Delay until"
  const ms = until ? time.parse(until.timestamp).ms - Date.now() : interval?.count * UNIT_MS[interval?.unit?.toLowerCase()];
  if (!Number.isFinite(ms)) fail('the delay needs a number and a unit');
  if (ms > MAX_TIMER_MS) throw new Unfinished('delays above 24 days are not supported');
  return Math.max(0, ms);
}
function durationMs(text) {
  const m = /^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$/.exec(text);
  if (!m) fail(`"${text}" is not a duration`);
  const [days, hours, minutes, seconds] = m.slice(1).map((n) => Number(n ?? 0));
  return Math.min(days * 864e5 + hours * 36e5 + minutes * 6e4 + seconds * 1e3, MAX_TIMER_MS);
}

// ---- Http ----

async function authorization(auth, fetch, signal) {
  if (!auth || auth.type === 'None') return null;
  if (auth.type === 'Raw') return auth.value;
  if (auth.type === 'Basic') return `Basic ${Buffer.from(`${auth.username}:${auth.password}`).toString('base64')}`;
  if (auth.type !== 'ActiveDirectoryOAuth' || !auth.secret) throw new Unfinished(`Http authentication of type "${auth.type}" is not supported`);
  const authority = (auth.authority ?? 'https://login.microsoftonline.com').replace(/\/+$/, '');
  const reply = await fetch(`${authority}/${encodeURIComponent(auth.tenant)}/oauth2/token`, {
    method: 'POST', signal,
    body: new URLSearchParams({ grant_type: 'client_credentials', resource: auth.audience, client_id: auth.clientId, client_secret: auth.secret }),
  });
  if (!reply.ok) fail(`signing in gave status ${reply.status}`);
  return `Bearer ${(await reply.json()).access_token}`;
}

async function readBody(reply) {
  const bytes = Buffer.from(await reply.arrayBuffer());
  if (!bytes.length) return null;
  const type = reply.headers.get('content-type') ?? 'application/octet-stream';
  if (/[/+]json\b/i.test(type)) {
    try { return readJson(bytes.toString('utf8')); } catch (error) { if (isUnfinished(error)) throw error; return bytes.toString('utf8'); }
  }
  if (/^text\/|[/+]xml\b/i.test(type)) return bytes.toString('utf8');
  return { '$content-type': type, $content: bytes.toString('base64') };
}

async function http(inputs, limit, fetch) {
  const url = new URL(inputs.uri);
  if (!/^https?:$/.test(url.protocol)) fail('only http and https addresses can be called');
  for (const [key, value] of Object.entries(inputs.queries ?? {})) url.searchParams.append(key, value);
  const headers = new Headers(inputs.headers ?? {});
  let { body } = inputs;
  if (body !== undefined && body !== null && typeof body !== 'string') {
    body = JSON.stringify(body);
    if (!headers.has('content-type')) headers.set('content-type', 'application/json');
  }
  const { type = 'default', count = 4, interval = 'PT7S', minimumInterval = 'PT5S', maximumInterval = 'PT1H' } = inputs.retryPolicy ?? {};
  const [step, least, most] = [interval, minimumInterval, maximumInterval].map(durationMs);
  if (!['default', 'none', 'fixed', 'exponential'].includes(type.toLowerCase())) throw new Unfinished(`the retry policy "${type}" is not supported`);
  const retries = type.toLowerCase() === 'none' ? 0 : count;
  const pause = (retry) => {
    if (type.toLowerCase() === 'fixed') return step;
    const low = Math.min(Math.max(retry === 1 ? 0 : step * 2 ** (retry - 2), least), most);
    return low + Math.random() * Math.max(0, Math.min(step * 2 ** (retry - 1), most) - low);
  };
  const stopAt = limit?.timeout ? AbortSignal.timeout(durationMs(limit.timeout)) : new AbortController().signal;
  try {
    for (let retry = 1; ; retry++) {
      let reply;
      let problem;
      try {
        const signal = AbortSignal.any([stopAt, AbortSignal.timeout(HTTP_TIMEOUT_MS)]);
        const token = await authorization(inputs.authentication, fetch, signal);
        if (token) headers.set('authorization', token);
        reply = await fetch(url, { method: inputs.method, headers, body: body ?? undefined, signal });
        reply = {
          statusCode: reply.status,
          // Power Automate shows names as Content-Type, but fetch gives lower case.
          headers: Object.fromEntries([...reply.headers].map(([k, v]) => [k.replace(/(^|-)[a-z]/g, (c) => c.toUpperCase()), v])),
          body: await readBody(reply),
        };
      } catch (error) {
        if (stopAt.aborted || isUnfinished(error)) throw error;
        problem = new ActionFailed(`the request failed: ${error.cause?.code ?? error.message}`, { code: 'RequestFailed' });
      }
      if (reply && reply.statusCode < 400) return reply;
      const again = !reply || reply.statusCode === 408 || reply.statusCode === 429 || reply.statusCode >= 500;
      if (!again || retry > retries) throw problem ?? new ActionFailed(`the server answered with status ${reply.statusCode}`, { outputs: reply, code: String(reply.statusCode) });
      await sleep(pause(retry), null, { signal: stopAt });
    }
  } catch (error) {
    if (stopAt.aborted) fail(`no result within ${limit.timeout}`, { status: 'TimedOut', code: 'ActionTimedOut' });
    throw error;
  }
}

// ---- Engine ----

// The options exist for tests: a fake network, each action's record, and a report for each finished run.
function create({ fetch = globalThis.fetch, onEnd = () => {}, onRecord = () => {} } = {}) {
  const runs = new Map();

  function context(run, inside) {
    const ctx = {
      actions: run.actions, results: run.results, items: run.items, parameters: run.parameters,
      trigger: run.trigger, workflow: run.workflow,
      variables: Object.fromEntries(Object.entries(run.variables).map(([name, v]) => [name, v.value])),
    };
    for (let level = inside; level; level = run.open[level.container].in) {
      if (Object.hasOwn(run.items, level.container)) return { ...ctx, item: run.items[level.container] };
    }
    return ctx;
  }

  const execute = {
    Compose: ({ inputs }, ctx) => resolve(inputs, ctx),
    InitializeVariable({ inputs }, ctx, run) {
      for (const { name, type, value } of inputs.variables) {
        const target = { type: String(resolve(type, ctx)).toLowerCase(), value: null };
        if (!TYPES[target.type]) fail(`unknown variable type ${type}`);
        // An array without a start value is an empty array, the others have no value yet.
        store(target, value === undefined ? (target.type === 'array' ? [] : null) : resolve(value, ctx));
        run.variables[resolve(name, ctx)] = target;
      }
      return null;
    },
    SetVariable({ inputs }, ctx, run) { store(variable(run, resolve(inputs.name, ctx)), resolve(inputs.value, ctx)); return null; },
    IncrementVariable({ inputs }, ctx, run) { add(run, resolve(inputs, ctx)); return null; },
    AppendToArrayVariable({ inputs }, ctx, run) { append(run, resolve(inputs, ctx), 'array'); return null; },
    AppendToStringVariable({ inputs }, ctx, run) { append(run, resolve(inputs, ctx), 'string'); return null; },
    ParseJson({ inputs }, ctx) {
      let content = resolve(inputs.content, ctx);
      if (content === null) fail('the content is null');
      if (typeof content === 'string') {
        try { content = readJson(content); } catch (error) { if (isUnfinished(error)) throw error; fail('the content is not valid JSON'); }
      }
      checkSchema(inputs.schema, content);
      return { body: content };
    },
    Query({ inputs }, ctx) {
      return { body: list(inputs.from, ctx).filter((item) => condition(inputs.where, { ...ctx, item })) };
    },
    Select({ inputs }, ctx) {
      return { body: list(inputs.from, ctx).map((item) => resolve(inputs.select, { ...ctx, item })) };
    },
    async Wait({ inputs }, ctx) { await sleep(waitMs(resolve(inputs, ctx))); return null; },
    Http: ({ inputs, limit }, ctx) => http(resolve(inputs, ctx), resolve(limit, ctx), fetch),
    Response({ inputs }, ctx, run) {
      const { statusCode = 200, headers = {}, body = null } = resolve(inputs, ctx);
      if (run.answered) fail('the caller already got a response', { code: 'ActionResponseConflict' });
      answer(run, Number(statusCode), body, headers);
      return { statusCode, headers, body };
    },
    Terminate({ inputs }, ctx) { return resolve(inputs, ctx); },
  };
  function list(source, ctx) {
    const value = resolve(source, ctx);
    return Array.isArray(value) ? value : fail(`expected an array but got ${describe(value)}`);
  }

  function answer(run, status, body, headers = {}) {
    run.answered = true;
    if (!run.res || run.res.headersSent) return;
    run.res.status(status).set(headers);
    if (body === null) run.res.end();
    else if (typeof body === 'string') { if (!run.res.get('content-type')) run.res.type('text/plain'); run.res.send(body); }
    else run.res.json(body);
  }

  // Error texts can quote a setting, and settings can be secrets.
  function mask(run, text) {
    return run.secrets.reduce((all, secret) => all.replaceAll(secret, '***'), String(text));
  }

  function end(run, status, error = null) {
    runs.delete(run.id);
    const report = { flow: run.workflow.name, run: run.id, status, error: error && mask(run, error), actions: {} };
    for (const [name, record] of Object.entries(run.actions)) if (record) report.actions[name] = record.status;
    if (run.expectsResponse && !run.answered) answer(run, 502, { error: 'The flow ended without a response.' });
    onEnd(report);
    return report;
  }

  // The run if every node this one waits for has reported, else null.
  function arrive(msg, key, waitFor) {
    const token = msg.flowescape;
    if (!token) throw new Error('This message does not belong to a run. Start the flow at its trigger.');
    const run = runs.get(token.run);
    if (!run) return null; // the run already ended, for example at a Terminate in another branch
    const arrived = (run.arrived[key] ??= new Set()).add(token.from);
    if (!waitFor.every((name) => arrived.has(name))) return null;
    delete run.arrived[key]; // ready for the next round of a loop
    return run;
  }
  const token = (run, from, payload) => ({ flowescape: { run: run.id, from }, payload });

  const COLORS = { Succeeded: 'green', Failed: 'red', TimedOut: 'red', Skipped: 'grey' };
  function record(run, node, action, { status, outputs = null, inputs = null, error, code, startTime = now() }) {
    const entry = {
      name: action.name, inputs, outputs, startTime, endTime: now(), status,
      code: code ?? (status === 'Skipped' ? 'ActionSkipped' : status === 'Succeeded' ? 'OK' : 'ActionFailed'),
      trackingId: randomUUID(), clientTrackingId: run.id, ...(error && { error: { code: code ?? 'ActionFailed', message: error } }),
    };
    run.actions[action.name] = entry;
    run.runAfter[action.name] = Object.keys(action.runAfter);
    if (action.in) {
      const results = run.results[action.in.container];
      if (run.open[action.in.container].spec.type !== 'Foreach') results.push(entry);
      else {
        // A loop has one entry for each action, with a list of what it did in each round, as in the example at
        // https://learn.microsoft.com/azure/logic-apps/expression-functions-reference#result
        const found = results.find((item) => item.name === action.name);
        if (found) found.outputs.push(entry);
        else results.push({ name: action.name, outputs: [entry] });
      }
    }
    node.status({ fill: COLORS[status], shape: 'dot', text: status });
    onRecord(entry, run.id);
    if (error) node.warn(`${action.name}: ${status}. ${mask(run, error)}`);
    return entry;
  }

  // Documented rule: a skipped last action counts as the status of the actions before it.
  function anyFailed(run, last, seen = new Set()) {
    return last.some((name) => {
      const status = run.actions[name]?.status;
      if (status !== 'Skipped') return status === 'Failed' || status === 'TimedOut';
      if (seen.has(name)) return false;
      seen.add(name);
      return anyFailed(run, run.runAfter[name], seen);
    });
  }

  function stop(run, node, action, error) {
    const message = `${action.name}: ${error.message}`;
    node.status({ fill: 'red', shape: 'ring', text: 'not converted' });
    node.error(`Run stopped. ${mask(run, message)}`);
    end(run, 'Failed', message);
  }

  function start(node, msg, triggerSpec, setting) {
    const spec = plain(triggerSpec);
    const { req } = msg;
    const res = msg.res?._res;
    const base = { answered: false, res, parameters: dict(), secrets: [], workflow: spec.workflow };
    try {
      if (spec.todo) throw new Unfinished(spec.todo);
      for (const [name, { setting: key, type, emptyAllowed }] of Object.entries(spec.settings)) {
        const value = setting(key);
        const empty = value === undefined || value === null || value === '';
        if (typeof value === 'string' && value.length > 3) base.secrets.push(value);
        Object.defineProperty(base.parameters, name, {
          enumerable: true,
          get() {
            // An error branch of the flow must not catch this
            if (empty && !emptyAllowed) throw new ExpressionError('unsupported', `the setting ${key} is empty, fill it in first`);
            if (empty) return '';
            return typeof value === 'string' && !/string$/i.test(type) ? JSON.parse(value) : plain(value);
          },
        });
      }
      base.secrets.sort((a, b) => b.length - a.length);
      const headers = {}; // rawHeaders keeps the names as the caller wrote them
      for (let i = 0; i < (req?.rawHeaders?.length ?? 0); i += 2) headers[req.rawHeaders[i]] = req.rawHeaders[i + 1];
      const outputs = copyExact(plain(req ? { headers, queries: req.query ?? {}, body: req.body ?? null } : { headers, body: msg.payload }));
      const triggerWith = (out) => ({ name: spec.name, outputs: out, startTime: now(), endTime: now(), status: 'Succeeded', code: 'OK' });
      const setup = (out) => ({ parameters: base.parameters, workflow: spec.workflow, trigger: triggerWith(out) });
      const each = spec.splitOn ? list(spec.splitOn, setup(outputs)).map((body) => ({ ...outputs, body })) : [outputs];
      // Conditions see one item, as in flows that filter a SharePoint trigger on triggerBody()?['Status'].
      const passed = each.filter((out) => (spec.conditions ?? []).every((rule) => condition(rule.expression, setup(out))));

      const later = spec.hasResponse && !spec.splitOn && passed.length > 0; // documented: split on answers 202 at once
      if (!later) answer(base, 202, null);
      node.status({ fill: 'green', shape: 'dot', text: `${passed.length} started` });
      return [passed.map((out) => {
        const id = randomUUID();
        const run = {
          ...base, id, trigger: triggerWith(out), expectsResponse: later, answered: false, res: later ? res : undefined,
          workflow: { ...spec.workflow, run: { id, name: id, type: 'Microsoft.Logic/workflows/runs' } },
          actions: Object.assign(dict(), Object.fromEntries(spec.actions.map((name) => [name, null]))),
          variables: dict(), items: dict(), results: dict(), open: dict(), arrived: dict(), runAfter: dict(),
        };
        runs.set(id, run);
        return token(run, '', out);
      })];
    } catch (error) {
      node.status({ fill: 'red', shape: 'ring', text: 'did not start' });
      node.error(`The flow did not start. ${mask(base, error.message)}`);
      answer(base, 500, { error: 'The flow did not start.' });
      onEnd({ flow: spec.workflow.name, run: null, status: 'NotStarted', error: mask(base, error.message), actions: {} });
      return null;
    }
  }

  // Which branch of a container runs. null means none.
  function openContainer(action, ctx, run) {
    switch (action.type) {
      case 'If': return { branch: condition(action.expression, ctx) ? 'yes' : 'no' };
      case 'Switch': {
        const value = resolve(action.expression, ctx);
        const match = Object.entries(action.cases ?? {}).find(([, wanted]) =>
          evaluate("@equals(variables('a'), variables('b'))", { variables: { a: value, b: resolve(wanted, ctx) } }));
        return { branch: match ? `case ${match[0]}` : 'default' };
      }
      case 'Foreach': {
        const items = list(action.foreach, ctx);
        if (!items.length) return { branch: null };
        run.items[action.name] = items[0];
        return { branch: 'foreach', items, index: 0 };
      }
      default: return { branch: 'scope' };
    }
  }

  async function run(node, msg, actionSpec, handler) {
    const action = plain(actionSpec);
    const names = Object.keys(action.runAfter);
    const run = arrive(msg, action.name, names.length ? names : [action.in?.container ?? '']);
    if (!run) return null;
    const startTime = now();
    const container = action.branches !== undefined;
    const wanted = (!action.in || run.open[action.in.container].branch === action.in.branch)
      && names.every((name) => action.runAfter[name].some((s) => s.toLowerCase() === run.actions[name].status.toLowerCase()));
    if (container) {
      run.results[action.name] = [];
      run.open[action.name] = { in: action.in, branch: null, status: 'Succeeded', startTime, spec: action };
    }
    const next = (payload) => action.branches?.map(() => token(run, action.name, payload)) ?? token(run, action.name, payload);
    if (!wanted) {
      if (container) run.open[action.name].status = 'Skipped';
      else record(run, node, action, { status: 'Skipped' });
      return next(null);
    }
    let inputs = null;
    try {
      const ctx = context(run, action.in);
      if (action.todo && !handler) throw new Unfinished(action.todo);
      if (container) {
        Object.assign(run.open[action.name], openContainer(action, ctx, run));
        return next(run.items[action.name] ?? null);
      }
      let outputs;
      if (handler) {
        const { host, authentication, ...rest } = action.inputs ?? {}; // the connection itself is not part of the conversion
        inputs = isObject(action.inputs) ? resolve(rest, ctx) : null;
        outputs = copyExact(plain(await handler(inputs)));
      } else outputs = await execute[action.type](action, ctx, run);
      if (!runs.has(run.id)) return null; // another branch ended the run while this one waited
      if (action.type === 'Terminate') {
        const status = outputs.runStatus;
        record(run, node, action, { status: 'Succeeded', outputs: null });
        const error = outputs.runError ? `${outputs.runError.code ?? ''}: ${outputs.runError.message ?? ''}` : null;
        node.log(`Run ended with status ${status}`);
        end(run, status, error);
        return null;
      }
      record(run, node, action, { status: 'Succeeded', inputs, outputs, startTime });
      return next(outputs);
    } catch (error) {
      if (!runs.has(run.id)) return null;
      if (isUnfinished(error)) { stop(run, node, action, error); return null; }
      if (container) Object.assign(run.open[action.name], { status: 'Failed', error: error.message });
      else record(run, node, action, { status: error.status === 'TimedOut' ? 'TimedOut' : 'Failed', inputs, outputs: plain(error.outputs), error: error.message, code: error.code, startTime });
      return next(null);
    }
  }

  // The closing node of a container. Outputs: 1 = done, 2 = next item (Foreach only).
  function close(node, msg, spec) {
    const { container, waitFor, loops } = plain(spec);
    const run = arrive(msg, `end of ${container}`, waitFor);
    if (!run) return null;
    const state = run.open[container];
    if (state.branch === null) run.results[container] = [];
    else {
      if (anyFailed(run, waitFor.filter((name) => name !== container))) state.failed = true;
      if (loops && state.index + 1 < state.items.length) {
        state.index += 1;
        run.items[container] = state.items[state.index];
        return [null, token(run, container, run.items[container])];
      }
    }
    delete run.items[container];
    const error = state.error ?? (state.failed ? 'an action inside failed' : undefined);
    record(run, node, state.spec, { status: error ? 'Failed' : state.status, error, startTime: state.startTime });
    return [token(run, container, null)];
  }

  function finish(node, msg, spec) {
    const { waitFor } = plain(spec);
    const run = arrive(msg, 'end of flow', waitFor);
    if (!run) return null;
    const failed = anyFailed(run, waitFor.filter((name) => name !== ''));
    const report = end(run, failed ? 'Failed' : 'Succeeded');
    node.status({ fill: failed ? 'red' : 'green', shape: 'dot', text: report.status });
    return { payload: report };
  }

  return { start, run, close, finish, runs }; // runs: step.js restores and saves a run's state
}

module.exports = { create };
