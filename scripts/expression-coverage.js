'use strict';
// Counts how many expressions in a folder of exported flows we can parse and run.
// Usage: node scripts/expression-coverage.js [folder]     (default: samples/pnp)
//
// "Runs" means evaluated without an error on made-up data. There are no real runs to replay, so for each
// expression this builds data of the type its functions need (a date for formatDateTime, an array for first).
// It proves the expression can run, not that the result equals Microsoft's.

const fs = require('node:fs');
const path = require('node:path');
const { parse, evaluate, functionNames, isSupported } = require('../runtime/expressions.js');

const folder = path.resolve(process.argv[2] ?? path.join(__dirname, '../samples/pnp'));

// ---- Collect ----

function* strings(value, where) {
  if (typeof value === 'string') yield { text: value, where };
  else if (value && typeof value === 'object') {
    for (const [key, child] of Object.entries(value)) yield* strings(child, [...where, key]);
  }
}

// One entry per expression: a string can hold several @{...}. A string that does not parse is one entry.
function expressionsIn(text) {
  try {
    const node = parse(text);
    if (node.type === 'template') return node.parts.filter((p) => p.source !== undefined).map((p) => ({ text: `@{${p.source}}`, node: p }));
    return text.startsWith('@') && !text.startsWith('@@') ? [{ text, node }] : [];
  } catch (e) {
    return [{ text, error: e.message }];
  }
}

// ---- Made-up data ----

const DATE = '2024-01-15T08:30:00Z';
const URI = 'https://contoso.example/sites/a';
const ANY = 'sample';
const WANT = {
  formatDateTime: [DATE, 'o'], parseDateTime: [DATE], startOfMonth: [DATE], dayOfWeek: [DATE], convertTimeZone: [DATE],
  addDays: [DATE, 1], addHours: [DATE, 1], addMinutes: [DATE, 1],
  and: Array(20).fill(true), not: [true], greater: [2, 1], int: ['7'], isInt: ['7'],
  div: [8, 2], mod: [8, 2], mul: [8, 2], sub: [8, 2], range: [0, 3], chunk: ['abcd', 1], substring: [ANY, 0, 1],
  startsWith: ['sample text'], endsWith: ['sample text'],
  length: [[ANY]], empty: [[ANY]], contains: [[ANY], ANY], join: [[ANY], ','], union: Array(20).fill([ANY]),
  setProperty: [{}], addProperty: [{}], uriHost: [URI], uriPath: [URI],
};
const GROUPS = { outputs: 'actions', body: 'actions', variables: 'variables', parameters: 'parameters', items: 'items', result: 'results' };

const isPlain = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
function merge(old, value) {
  if (old === undefined || old === ANY) return value;
  if ((isPlain(old) && isPlain(value)) || (Array.isArray(old) && Array.isArray(value))) {
    for (const key of Object.keys(value)) old[key] = merge(old[key], value[key]);
  }
  return old;
}
const nest = (keys, value) => keys.reduceRight((inner, key) => ({ [key]: inner }), value);
const listWith = (index, value) => Array.from({ length: index + 1 }, (_, i) => (i === index ? value : structuredClone(isPlain(value) ? {} : ANY)));

// Fills the context so that this expression can produce the wanted value.
function supply(node, want, ctx) {
  const put = (...keys) => merge(ctx, nest(keys, want));
  if (node.type === 'array') return node.items.forEach((n) => supply(n, ANY, ctx));
  if (node.type === 'member') {
    let key = node.key.value;
    if (node.key.type !== 'literal') {
      supply(node.key, node.key.name === 'item' || node.key.name === 'variables' ? 0 : 'key', ctx);
      key = evaluate(`@${print(node.key)}`, ctx);
    }
    return supply(node.object, typeof key === 'number' ? listWith(key, want) : nest(key.split('/'), want), ctx);
  }
  if (node.type !== 'call') return undefined;

  const { name, args } = node;
  const group = GROUPS[name];
  if (group) {
    const id = args[0].value;
    if (name === 'body') return put(group, id, 'outputs', 'body');
    return name === 'outputs' ? put(group, id, 'outputs') : put(group, id);
  }
  if (name === 'trigger' || name === 'item' || name === 'workflow') return put(name);
  if (name === 'triggerOutputs') return put('trigger', 'outputs');
  if (name === 'triggerBody') return put('trigger', 'outputs', 'body');

  let wants = WANT[name] ?? [];
  if (name === 'first' || name === 'last') wants = [[want]];
  if (name === 'json') wants = [JSON.stringify(want)];
  if (name === 'decodeBase64' || name === 'base64ToString') wants = [Buffer.from(want).toString('base64')];
  if (name === 'split') wants = [Array.isArray(want) && args[1].type === 'literal' ? want.join(args[1].value) : ANY];
  if (name === 'if') wants = [true, want, want];
  if (name === 'indexOf' && args[1].type === 'literal') wants = [ANY + args[1].value]; // so the text is found
  if (name === 'coalesce') wants = args.map(() => want);
  if (['toLower', 'trim', 'replace'].includes(name)) wants = [want];
  return args.forEach((arg, i) => supply(arg, structuredClone(wants[i] ?? ANY), ctx));
}
function print(node) {
  if (node.type === 'literal') return typeof node.value === 'string' ? `'${node.value.replaceAll("'", "''")}'` : String(node.value);
  if (node.type === 'member') return `${print(node.object)}${node.safe ? '?' : ''}[${print(node.key)}]`;
  return `${node.name}(${node.args.map(print).join(',')})`;
}

// ---- Report ----

const files = fs.readdirSync(folder, { recursive: true }).filter((f) => f.endsWith('.json')).sort();
const found = [];
let skipped = 0;
let stringCount = 0;
for (const file of files) {
  const flow = JSON.parse(fs.readFileSync(path.join(folder, file), 'utf8').replace(/^\uFEFF/, ''));
  for (const { text, where } of strings(flow, [])) {
    const list = expressionsIn(text);
    // "description" is a note for people. The service never evaluates it.
    if (where.at(-1) === 'description' && !where.includes('inputs')) { skipped += list.length; continue; }
    if (list.length) stringCount++;
    for (const item of list) found.push({ ...item, at: `${path.basename(file)} > ${where.slice(2).join(' > ')}` });
  }
}

const allNames = new Map();
for (const item of found) {
  if (!item.node) continue;
  const names = functionNames(item.node);
  for (const name of names) allNames.set(name.toLowerCase(), name);
  item.missing = [...new Set(names.filter((n) => !isSupported(n)))];
  if (item.missing.length) continue;
  try {
    const ctx = {};
    supply(item.node, ANY, ctx);
    evaluate(item.text, ctx);
    item.runs = true;
  } catch (e) {
    item.error = e.message;
  }
}

const parsed = found.filter((f) => f.node);
const supportedOnly = parsed.filter((f) => !f.missing.length);
const runs = found.filter((f) => f.runs);
const percent = (n) => `${n} (${((100 * n) / found.length).toFixed(1)}%)`;
const show = (list, reason) => {
  for (const item of list) console.log(`  ${item.at}\n    ${reason(item)}\n    ${item.text.replace(/\s+/g, ' ')}`);
};

console.log(`Flows:                          ${files.length}`);
console.log(`Expressions:                    ${found.length} in ${stringCount} strings (${skipped} more in descriptions, not evaluated)`);
console.log(`Parse:                          ${percent(parsed.length)}`);
console.log(`Use only supported functions:   ${percent(supportedOnly.length)}`);
console.log(`Run on made-up data:            ${percent(runs.length)}`);
console.log(`Different functions used:       ${allNames.size}, supported ${[...allNames.values()].filter(isSupported).length}`);

console.log(`\nDo not parse: ${found.length - parsed.length}`);
show(found.filter((f) => !f.node), (f) => f.error);
const unsupported = parsed.filter((f) => f.missing.length);
console.log(`\nUnsupported: ${unsupported.length}, functions: ${[...new Set(unsupported.flatMap((f) => f.missing))].sort().join(', ') || 'none'}`);
show(unsupported, (f) => `missing: ${f.missing.join(', ')}`);
console.log(`\nSupported but failed to run: ${supportedOnly.length - runs.length}`);
show(supportedOnly.filter((f) => !f.runs), (f) => f.error);

if (!found.length || runs.length / found.length < 0.9) process.exitCode = 1;
