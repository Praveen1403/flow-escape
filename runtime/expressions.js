'use strict';
// Parses and evaluates Power Automate workflow expressions. Never uses eval.
// Matches documented behaviour: https://learn.microsoft.com/azure/logic-apps/expression-functions-reference

const { randomInt, randomUUID } = require('node:crypto');
const { isDeepStrictEqual } = require('node:util');
const time = require('./datetime.js');

// kind: "syntax", "unsupported" (something only we cannot do, which stops the whole run) or "runtime".
class ExpressionError extends Error {
  constructor(kind, message) {
    super(message);
    this.name = 'ExpressionError';
    this.kind = kind;
  }
}
const fail = (message) => { throw new ExpressionError('runtime', message); };

// ---- Numbers ----

// JavaScript rounds whole numbers above 2^53 and has a negative zero that is not equal to 0. .NET integers have neither.
function exact(value, isWhole = true) {
  if (value === 0) return 0;
  if (isWhole && Number.isInteger(value) && !Number.isSafeInteger(value)) throw new ExpressionError('unsupported', 'a whole number is too large to be exact here');
  return value;
}
const exactItem = (_, value, info) => (typeof value === 'number' ? exact(value, !/[.e]/i.test(info?.source ?? '')) : value);
const readJson = (text) => JSON.parse(text, exactItem);
// A copy of data that something else has parsed. There 1e20 looks like a whole number too, so it is refused as well.
function copyExact(value) {
  if (typeof value === 'number') return exact(value);
  if (Array.isArray(value)) return value.map(copyExact);
  return value !== null && typeof value === 'object' ? Object.fromEntries(Object.entries(value).map(([key, item]) => [key, copyExact(item)])) : value;
}

// ---- Parser ----

const NAME = /[A-Za-z_$][\w$]*/y;
const NUMBER = /[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?/y;
const STRING = /'((?:[^']|'')*)'/y;
const CONSTANTS = new Map([['true', true], ['false', false], ['null', null]]);

function parseAt(text, start) {
  let at = start;
  const error = (message) => { throw new ExpressionError('syntax', `${message} at position ${at}: ${text.slice(start)}`); };
  const skip = () => { while (/\s/.test(text[at] ?? '')) at++; };
  const take = (token) => {
    skip();
    if (!text.startsWith(token, at)) return false;
    at += token.length;
    return true;
  };
  const match = (pattern) => {
    pattern.lastIndex = at;
    const m = pattern.exec(text);
    if (m) at += m[0].length;
    return m;
  };
  const list = (close) => {
    const items = [];
    if (take(close)) return items;
    do items.push(expression()); while (take(','));
    if (!take(close)) error(`Expected "," or "${close}"`);
    return items;
  };

  function primary() {
    skip();
    let m;
    if ((m = match(STRING))) return { type: 'literal', value: m[1].replaceAll("''", "'") };
    if ((m = match(NUMBER))) {
      const float = /[.e]/i.test(m[0]);
      return { type: 'literal', value: exact(Number(m[0]), !float), float };
    }
    if (take('[')) return { type: 'array', items: list(']') };
    if (!(m = match(NAME))) error('Expected a value');
    if (take('(')) return { type: 'call', name: m[0], args: list(')') };
    if (!CONSTANTS.has(m[0])) error(`Unknown name "${m[0]}"`);
    return { type: 'literal', value: CONSTANTS.get(m[0]) };
  }

  function expression() {
    let node = primary();
    for (;;) {
      const safe = take('?');
      let key;
      if (take('[')) {
        key = expression();
        if (!take(']')) error('Expected "]"');
      } else if (take('.')) {
        skip();
        const m = match(NAME);
        if (!m) error('Expected a property name');
        key = { type: 'literal', value: m[0] };
      } else if (safe) error('Expected "." or "[" after "?"');
      else return node;
      node = { type: 'member', object: node, key, safe };
    }
  }

  const node = expression();
  skip();
  return { node, end: at };
}

// Returns a literal, an expression, or { type: "template", parts } for text with @{...} inside.
function parse(text) {
  if (text.startsWith('@') && !text.startsWith('@@') && !text.startsWith('@{')) {
    const { node, end } = parseAt(text, 1);
    if (end !== text.length) throw new ExpressionError('syntax', `Unexpected text at position ${end}: ${text}`);
    return node;
  }
  const parts = [];
  let literal = '';
  let at = 0;
  if (text.startsWith('@@')) { literal = '@'; at = 2; }
  while (at < text.length) {
    if (text.startsWith('@@{', at)) {
      literal += '@{';
      at += 3;
    } else if (text.startsWith('@{', at)) {
      const { node, end } = parseAt(text, at + 2);
      if (text[end] !== '}') throw new ExpressionError('syntax', `Expected "}" at position ${end}: ${text.slice(at)}`);
      if (literal) parts.push({ type: 'literal', value: literal });
      literal = '';
      parts.push({ ...node, source: text.slice(at + 2, end) });
      at = end + 1;
    } else literal += text[at++];
  }
  if (!parts.length) return { type: 'literal', value: literal };
  if (literal) parts.push({ type: 'literal', value: literal });
  return { type: 'template', parts };
}

// ---- Values ----

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const typeName = (v) => (v === null ? 'null' : Array.isArray(v) ? 'array' : typeof v);

function toText(v) {
  if (v === null) return '';
  if (typeof v === 'boolean') return v ? 'True' : 'False';
  return typeof v === 'object' ? JSON.stringify(v) : String(v);
}

const CHECKS = {
  string: (v) => typeof v === 'string',
  number: (v) => typeof v === 'number',
  integer: Number.isSafeInteger,
  boolean: (v) => typeof v === 'boolean',
  array: Array.isArray,
  object: isObject,
};
function need(value, ...types) {
  if (!types.some((type) => CHECKS[type](value))) fail(`expected ${types.join(' or ')} but got ${typeName(value)}`);
  return value;
}

// Flows write paths as one key: outputs('X')?['body/value']. A property with that exact name wins.
function find(object, key) {
  if (Object.hasOwn(object, key)) return { value: object[key] };
  for (let i = key.indexOf('/'); i > 0; i = key.indexOf('/', i + 1)) {
    const head = key.slice(0, i);
    if (Object.hasOwn(object, head) && isObject(object[head])) {
      const found = find(object[head], key.slice(i + 1));
      if (found) return found;
    }
  }
  return undefined;
}

function getMember(object, key, safe) {
  if (object === null) return safe ? null : fail(`cannot read "${key}" of null`);
  if (Array.isArray(object)) {
    need(key, 'integer');
    if (key >= 0 && key < object.length) return object[key];
    return safe ? null : fail(`index ${key} is outside the array (length ${object.length})`);
  }
  if (!isObject(object)) fail(`cannot read "${key}" of a ${typeName(object)}`);
  const found = find(object, need(key, 'string'));
  if (found) return found.value ?? null;
  return safe ? null : fail(`property "${key}" does not exist, available: ${Object.keys(object).join(', ')}`);
}

// ---- Functions ----

function fromContext(ctx, group, name) {
  need(name, 'string');
  if (!ctx[group] || !Object.hasOwn(ctx[group], name)) fail(`"${name}" was not found in ${group}`);
  return ctx[group][name];
}
function given(ctx, key) {
  if (ctx[key] === undefined) fail(`"${key}" is not available here`);
  return ctx[key];
}
const outputs = (ctx, name) => fromContext(ctx, 'actions', name)?.outputs ?? null;
const triggerOutputs = (ctx) => given(ctx, 'trigger')?.outputs ?? null;
const bodyOf = (out) => (isObject(out) && Object.hasOwn(out, 'body') ? out.body : null);

const readTime = (text) => time.parse(need(text, 'string'));
const now = (ctx) => time.parse(ctx.now ?? new Date().toISOString());
const shifted = (date, amount, unit, format) => time.format(time.shift(date, need(amount, 'integer'), need(unit, 'string')), format);
const addTime = (unit) => ([text, amount, format]) => shifted(readTime(text), amount, unit, format);
const startOf = (setStart) => ([text, format]) => {
  const date = readTime(text);
  return time.format({ ...date, ms: setStart(new Date(date.ms)), ticks: 0 }, format);
};
function dateDifference([start, end]) {
  const [from, to] = [start, end].map((text) => { const { ms, ticks } = readTime(text); return BigInt(ms) * 10000n + BigInt(ticks); });
  let left = to < from ? from - to : to - from;
  const take = (size) => { const n = left / size; left %= size; return n; };
  const [days, ...clock] = [864000000000n, 36000000000n, 600000000n, 10000000n].map(take);
  return `${to < from ? '-' : ''}${days ? `${days}.` : ''}${clock.map((n) => String(n).padStart(2, '0')).join(':')}${left ? `.${String(left).padStart(7, '0')}` : ''}`;
}

function base64ToString([text]) {
  const compact = need(text, 'string').replace(/\s/g, '');
  if (compact.length % 4 || !/^[A-Za-z0-9+/]*={0,2}$/.test(compact)) fail('not a valid base64 string');
  return Buffer.from(compact, 'base64').toString('utf8');
}
const toBase64 = ([text]) => Buffer.from(need(text, 'string')).toString('base64');
function dataUriToString([text]) {
  const m = /^data:[^,]*;base64,/i.exec(need(text, 'string'));
  return m ? base64ToString([text.slice(m[0].length)]) : fail('only a data URI in base64 can be read');
}
const encodeUri = ([a]) => encodeURIComponent(need(a, 'string')).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
const decodeUri = ([a]) => decodeURIComponent(need(a, 'string'));
function url(text) {
  if (!URL.canParse(need(text, 'string'))) fail(`"${text}" is not an absolute URI`);
  return new URL(text);
}
function parseJson(text) {
  try { return readJson(text); } catch (e) { if (e instanceof ExpressionError) throw e; return fail(`not valid JSON: ${e.message}`); }
}
function guid([format = 'D']) {
  const id = randomUUID();
  const hex = id.replaceAll('-', '');
  const bytes = hex.slice(16).match(/../g).map((b) => `0x${b}`).join(',');
  const shapes = {
    D: id, N: hex, B: `{${id}}`, P: `(${id})`,
    X: `{0x${hex.slice(0, 8)},0x${hex.slice(8, 12)},0x${hex.slice(12, 16)},{${bytes}}}`,
  };
  return Object.hasOwn(shapes, need(format, 'string').toUpperCase()) ? shapes[format.toUpperCase()] : fail(`"${format}" is not a GUID format`);
}
// JavaScript has one number type, so div() reads from the expression whether a whole number is a float.
// shortcut: a whole float from a variable, action or JSON (5.0) still looks like an integer, fix if a flow divides one
const KEEPS_FLOAT = ['add', 'div', 'max', 'min', 'mod', 'mul', 'sub'];
function givesFloat(node) {
  if (node.type !== 'call') return node.float === true;
  const name = node.name.toLowerCase();
  if (name === 'if') return node.args.slice(1).some(givesFloat);
  return name === 'float' || name === 'pow' || (KEEPS_FLOAT.includes(name) && node.args.some(givesFloat));
}
function math(work) {
  return ([a, b]) => {
    const value = work(need(a, 'number'), need(b, 'number'));
    if (!Number.isFinite(value)) fail('the result is not a number we can hold');
    if (Number.isInteger(a) && Number.isInteger(b) && !Number.isSafeInteger(value)) fail('the result is too large to be exact');
    return value;
  };
}
function readFloat(text, locale = 'en-us') {
  time.checkLocale(locale);
  const separators = Object.fromEntries(new Intl.NumberFormat(locale).formatToParts(12345.6).map((p) => [p.type, p.value]));
  // As documented, group separators may sit anywhere before the decimal mark and the sign may come last.
  const [whole, ...rest] = need(text, 'string').trim().split(separators.decimal);
  const plain = [whole.replaceAll(separators.group, ''), ...rest].join('.');
  const m = /^([+-]?)(\d+(?:\.\d*)?|\.\d+)(e[+-]?\d+)?([+-]?)$/i.exec(plain);
  if (!m || (m[1] && m[4])) return null;
  const value = Number(m[2] + (m[3] ?? ''));
  if (!Number.isFinite(value)) return null;
  return m[1] === '-' || m[4] === '-' ? -value : value;
}
function toBool([value]) {
  if (typeof value === 'boolean') return value;
  if (typeof value === 'number') return need(value, 'integer') !== 0;
  const text = lower(value).trim();
  return text === 'true' || (text === 'false' ? false : fail(`"${value}" is not true or false`));
}
function compare(test) {
  return ([a, b]) => {
    need(a, 'number', 'string');
    return test(a, need(b, typeof a));
  };
}
function extreme(pick) {
  return (args) => {
    const numbers = args.length === 1 ? need(args[0], 'array') : args;
    if (!numbers.length) fail('the array is empty');
    return numbers.map((n) => need(n, 'number')).reduce((a, b) => pick(a, b));
  };
}
function strongEquals([first, ...others]) {
  for (const other of others) {
    if (first !== null && other !== null && typeName(first) !== typeName(other)) fail(`cannot compare ${typeName(first)} with ${typeName(other)}`);
  }
  return others.every((other) => isDeepStrictEqual(first, other));
}
function divide([a, b], ctx, nodes) {
  need(a, 'number');
  if (need(b, 'number') === 0) fail('cannot divide by zero');
  const float = !Number.isInteger(a) || !Number.isInteger(b) || nodes.some(givesFloat);
  return float ? a / b : Math.trunc(a / b);
}
function equal(a, b) {
  if (typeof a === 'boolean' && typeof b === 'number') return Number(a) === b;
  if (typeof a === 'number' && typeof b === 'boolean') return a === Number(b);
  return isDeepStrictEqual(a, b);
}
function contains([collection, value]) {
  need(collection, 'string', 'array', 'object');
  if (Array.isArray(collection)) return collection.some((item) => isDeepStrictEqual(item, value));
  need(value, 'string');
  return typeof collection === 'string' ? collection.includes(value) : Object.hasOwn(collection, value);
}
function union(items) {
  if (items.every(isObject)) return items.reduce((a, b) => ({ ...a, ...b }));
  const out = [];
  for (const item of items.flatMap((a) => need(a, 'array'))) if (!out.some((o) => isDeepStrictEqual(o, item))) out.push(item);
  return out;
}
function chunk([collection, size]) {
  need(collection, 'string', 'array');
  if (need(size, 'integer') < 1) fail('chunk length must be at least 1');
  const out = [];
  for (let i = 0; i < collection.length; i += size) out.push(collection.slice(i, i + size));
  return out;
}
function intersection(lists) {
  const [first, ...others] = lists.map((a) => need(a, 'array')); // shortcut: arrays only, the page shows no example with objects
  return union([first]).filter((item) => others.every((list) => list.some((o) => isDeepStrictEqual(o, item))));
}
function lastIndexOf([text, part]) {
  if (need(part, 'string') === '') return Math.max(need(text, 'string').length - 1, 0); // as documented
  return lower(text).lastIndexOf(lower(part));
}
const count = (n) => (need(n, 'integer') < 0 ? fail('the count is below zero') : n);
function substring([text, start, length]) {
  need(text, 'string');
  need(start, 'integer');
  const end = length === undefined ? text.length : start + need(length, 'integer');
  if (start < 0 || end < start || end > text.length) fail('substring is outside the text');
  return text.slice(start, end);
}
function range([start, count]) {
  need(start, 'integer');
  if (need(count, 'integer') < 1 || count > 100000 || start + count > 2147483647) fail('range count must be 1 to 100000');
  return Array.from({ length: count }, (_, i) => start + i);
}
function toInt([value]) {
  if (typeof value === 'number') return need(value, 'integer');
  if (!/^\s*[+-]?\d+\s*$/.test(need(value, 'string'))) fail(`"${value}" is not an integer`);
  return need(Number(value), 'integer');
}
const withKey = (object, key, value) => ({ ...need(object, 'object'), [need(key, 'string')]: value });
const lower = (text) => need(text, 'string').toLowerCase();

// name: [fewest arguments, most arguments, (args, context, argument nodes) => value]
const FUNCTIONS = {
  // Values from the run
  trigger: [0, 0, (_, ctx) => given(ctx, 'trigger')],
  triggerOutputs: [0, 0, (_, ctx) => triggerOutputs(ctx)],
  triggerBody: [0, 0, (_, ctx) => bodyOf(triggerOutputs(ctx))],
  actions: [1, 1, ([name], ctx) => fromContext(ctx, 'actions', name)],
  outputs: [1, 1, ([name], ctx) => outputs(ctx, name)],
  body: [1, 1, ([name], ctx) => bodyOf(outputs(ctx, name))],
  result: [1, 1, ([name], ctx) => fromContext(ctx, 'results', name)],
  variables: [1, 1, ([name], ctx) => fromContext(ctx, 'variables', name)],
  parameters: [1, 1, ([name], ctx) => fromContext(ctx, 'parameters', name)],
  items: [1, 1, ([name], ctx) => fromContext(ctx, 'items', name)],
  item: [0, 0, (_, ctx) => given(ctx, 'item')],
  workflow: [0, 0, (_, ctx) => given(ctx, 'workflow')],

  // Logic. "if" is handled in evaluateNode because it runs only the chosen branch.
  if: [3, 3],
  and: [1, Infinity, (args) => args.map((a) => need(a, 'boolean')).every(Boolean)],
  or: [1, Infinity, (args) => args.map((a) => need(a, 'boolean')).some(Boolean)],
  not: [1, 1, ([a]) => !need(a, 'boolean')],
  equals: [2, 2, ([a, b]) => equal(a, b)],
  strongEquals: [2, Infinity, strongEquals],
  greater: [2, 2, compare((a, b) => a > b)],
  greaterOrEquals: [2, 2, compare((a, b) => a >= b)],
  less: [2, 2, compare((a, b) => a < b)],
  lessOrEquals: [2, 2, compare((a, b) => a <= b)],
  coalesce: [1, Infinity, (args) => args.find((a) => a !== null) ?? null],

  // Text
  concat: [1, Infinity, (args) => args.map(toText).join('')],
  string: [1, 1, ([a]) => toText(a)],
  toLower: [1, 1, ([a]) => lower(a)],
  toUpper: [1, 1, ([a]) => need(a, 'string').toUpperCase()],
  trim: [1, 1, ([a]) => need(a, 'string').trim()],
  startsWith: [2, 2, ([a, b]) => lower(a).startsWith(lower(b))],
  endsWith: [2, 2, ([a, b]) => lower(a).endsWith(lower(b))],
  indexOf: [2, 2, ([a, b]) => lower(a).indexOf(lower(b))],
  lastIndexOf: [2, 2, lastIndexOf],
  slice: [2, 3, ([text, start, end]) => need(text, 'string').slice(need(start, 'integer'), end === undefined ? undefined : need(end, 'integer'))],
  replace: [3, 3, ([text, from, to]) => {
    if (need(from, 'string') === '') fail('the text to replace is empty');
    need(to, 'string');
    return need(text, 'string').replaceAll(from, () => to);
  }],
  split: [2, 2, ([text, by]) => (need(by, 'string') === '' ? [need(text, 'string')] : need(text, 'string').split(by))],
  substring: [2, 3, substring],
  guid: [0, 1, guid],

  // Collections
  array: [1, 1, ([a]) => [a]],
  createArray: [1, Infinity, (args) => args],
  chunk: [2, 2, chunk],
  contains: [2, 2, contains],
  empty: [1, 1, ([a]) => a === null || (isObject(a) ? Object.keys(a) : need(a, 'string', 'array', 'object')).length === 0],
  first: [1, 1, ([a]) => need(a, 'string', 'array')[0] ?? (typeof a === 'string' ? '' : null)],
  last: [1, 1, ([a]) => need(a, 'string', 'array').at(-1) ?? (typeof a === 'string' ? '' : null)],
  join: [2, 2, ([list, by]) => need(list, 'array').map(toText).join(need(by, 'string'))],
  length: [1, 1, ([a]) => need(a, 'string', 'array').length],
  range: [2, 2, range],
  union: [1, Infinity, union],
  intersection: [1, Infinity, intersection],
  take: [2, 2, ([a, n]) => need(a, 'string', 'array').slice(0, count(n))],
  skip: [2, 2, ([a, n]) => need(a, 'array').slice(count(n))],
  reverse: [1, 1, ([a]) => need(a, 'array').toReversed()],

  // Objects and conversion
  addProperty: [3, 3, ([object, key, value]) => {
    if (Object.hasOwn(need(object, 'object'), need(key, 'string'))) fail(`property "${key}" already exists`);
    return withKey(object, key, value);
  }],
  setProperty: [3, 3, (args) => withKey(...args)],
  removeProperty: [2, 2, ([object, key]) => {
    need(key, 'string');
    return Object.fromEntries(Object.entries(need(object, 'object')).filter(([name]) => name !== key));
  }],
  json: [1, 1, ([text]) => (text === null ? {} : parseJson(need(text, 'string')))],
  int: [1, 1, toInt],
  float: [1, 2, ([text, locale]) => {
    if (typeof text === 'number') return text;
    return readFloat(text, locale) ?? fail(`"${text}" is not a floating-point number`);
  }],
  bool: [1, 1, toBool],
  isFloat: [1, 2, ([text, locale]) => readFloat(text, locale) !== null],
  isInt: [1, 1, ([a]) => /^[+-]?\d+$/.test(need(a, 'string'))],
  base64ToString: [1, 1, base64ToString],
  decodeBase64: [1, 1, base64ToString],
  base64: [1, 1, toBase64],
  encodeBase64: [1, 1, toBase64],
  base64ToJson: [1, 1, (args) => parseJson(base64ToString(args))],
  dataUri: [1, 1, (args) => `data:text/plain;charset=utf-8;base64,${toBase64(args)}`],
  dataUriToString: [1, 1, dataUriToString],
  encodeUriComponent: [1, 1, encodeUri],
  uriComponent: [1, 1, encodeUri],
  decodeUriComponent: [1, 1, decodeUri],
  uriComponentToString: [1, 1, decodeUri],
  uriHost: [1, 1, ([a]) => url(a).hostname],
  uriPath: [1, 1, ([a]) => url(a).pathname],
  uriPathAndQuery: [1, 1, ([a]) => url(a).pathname + url(a).search],
  uriQuery: [1, 1, ([a]) => url(a).search],
  uriPort: [1, 1, ([a]) => Number(url(a).port || { 'http:': 80, 'https:': 443, 'ftp:': 21 }[url(a).protocol] || fail('the address has no port'))],

  // Numbers
  add: [2, 2, math((a, b) => a + b)],
  div: [2, 2, divide],
  mod: [2, 2, ([a, b]) => (need(b, 'number') === 0 ? fail('cannot divide by zero') : need(a, 'number') % b)],
  mul: [2, 2, math((a, b) => a * b)],
  sub: [2, 2, math((a, b) => a - b)],
  pow: [2, 2, math((a, b) => a ** b)],
  min: [1, Infinity, extreme(Math.min)],
  max: [1, Infinity, extreme(Math.max)],
  rand: [2, 2, ([from, to]) => {
    if (need(from, 'integer') >= need(to, 'integer')) fail('the maximum must be above the minimum');
    return randomInt(from, to);
  }],

  // Dates
  utcNow: [0, 1, ([format], ctx) => time.format(now(ctx), format)],
  addDays: [2, 3, addTime('day')],
  addHours: [2, 3, addTime('hour')],
  addMinutes: [2, 3, addTime('minute')],
  addSeconds: [2, 3, addTime('second')],
  addToTime: [3, 4, ([text, amount, unit, format]) => shifted(readTime(text), amount, unit, format)],
  subtractFromTime: [3, 4, ([text, amount, unit, format]) => shifted(readTime(text), -need(amount, 'integer'), unit, format)],
  getFutureTime: [2, 3, ([amount, unit, format], ctx) => shifted(now(ctx), amount, unit, format)],
  getPastTime: [2, 3, ([amount, unit, format], ctx) => shifted(now(ctx), -need(amount, 'integer'), unit, format)],
  startOfHour: [1, 2, startOf((d) => d.setUTCMinutes(0, 0, 0))],
  startOfDay: [1, 2, startOf((d) => d.setUTCHours(0, 0, 0, 0))],
  startOfMonth: [1, 2, startOf((d) => { d.setUTCDate(1); return d.setUTCHours(0, 0, 0, 0); })],
  dayOfMonth: [1, 1, ([text]) => new Date(readTime(text).ms).getUTCDate()],
  dayOfYear: [1, 1, ([text]) => { const d = new Date(readTime(text).ms); return Math.floor((d - new Date(d).setUTCMonth(0, 1)) / 86400000) + 1; }],
  dateDifference: [2, 2, dateDifference],
  dayOfWeek: [1, 1, ([text]) => new Date(readTime(text).ms).getUTCDay()],
  formatDateTime: [1, 3, ([text, format, locale]) => time.format(readTime(text), format, locale)],
  parseDateTime: [1, 3, ([text, locale = 'en-us', format]) => {
    time.checkLocale(locale);
    if (format !== undefined) return time.format(time.parseExact(need(text, 'string'), format));
    // shortcut: other locales need their own day and month order, add when a real flow uses one
    if (!/^en-us$/i.test(locale)) throw new ExpressionError('unsupported', 'parseDateTime needs a format for locales other than en-us');
    return time.format(readTime(text));
  }],
  convertFromUtc: [2, 3, ([text, to, format]) => time.format(time.convert(readTime(text), 'UTC', to), format)],
  convertToUtc: [2, 3, ([text, from, format]) => time.format(time.convert(readTime(text), from, 'UTC'), format)],
  convertTimeZone: [3, 4, ([text, from, to, format]) => time.format(time.convert(readTime(text), from, to), format)],
};

// Function names ignore case: real flows call utcnow() and adddays().
const BY_NAME = new Map(Object.entries(FUNCTIONS).map(([name, entry]) => [name.toLowerCase(), entry]));
const isSupported = (name) => BY_NAME.has(name.toLowerCase());

// ---- Evaluator ----

// Every function name used, so an unknown one fails even inside a branch that would not run.
function functionNames(node) {
  const inner = [...(node.parts ?? []), ...(node.items ?? []), ...(node.args ?? [])];
  if (node.type === 'member') inner.push(node.object, node.key);
  return [...(node.type === 'call' ? [node.name] : []), ...inner.flatMap(functionNames)];
}

function evaluateNode(node, ctx) {
  const run = (child) => evaluateNode(child, ctx);
  switch (node.type) {
    case 'literal': return node.value;
    case 'array': return node.items.map(run);
    case 'template': return node.parts.map((part) => toText(run(part))).join('');
    case 'member': return getMember(run(node.object), run(node.key), node.safe);
    case 'call': return call(node, ctx, run);
  }
}

function call({ name, args }, ctx, run) {
  const [fewest, most, fn] = BY_NAME.get(name.toLowerCase());
  try {
    if (args.length < fewest || args.length > most) fail(`wrong number of arguments (${args.length})`);
    if (!fn) return run(args[need(run(args[0]), 'boolean') ? 1 : 2]);
    const value = fn(args.map(run), ctx, args) ?? null;
    return value === 0 ? 0 : value; // not -0, which arithmetic can give
  } catch (e) {
    if (e instanceof ExpressionError && e.inFunction) throw e;
    const error = new ExpressionError(e.kind === 'unsupported' ? e.kind : 'runtime', `${name}(): ${e.message}`);
    error.inFunction = true;
    throw error;
  }
}

// Evaluates one JSON string value from a flow. The context shape is shown in tests/expressions.test.js.
function evaluate(text, ctx = {}) {
  const node = parse(text);
  const unknown = [...new Set(functionNames(node).filter((name) => !isSupported(name)))];
  if (unknown.length) throw new ExpressionError('unsupported', `Unsupported function: ${unknown.join(', ')}`);
  return evaluateNode(node, ctx);
}

module.exports = { parse, evaluate, readJson, copyExact, functionNames, givesFloat, isSupported, supported: Object.keys(FUNCTIONS), ExpressionError };
