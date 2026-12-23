'use strict';
// Reads a JSON list of flow strings on stdin and says what a person must check in each. Prints no part of the text.
const { parse, functionNames, givesFloat, isSupported } = require('./expressions.js');

const WHOLE = new Set(['int', 'length', 'indexof', 'dayofweek', 'rand']); // always give a whole number
const MATH = new Set(['add', 'div', 'max', 'min', 'mod', 'mul', 'sub']);
function mayHideFloat(node) {
  if (node.type === 'literal') return false;
  if (node.type !== 'call') return true;
  const name = node.name.toLowerCase();
  if (WHOLE.has(name)) return false;
  if (MATH.has(name)) return node.args.some(mayHideFloat);
  return name === 'if' ? node.args.slice(1).some(mayHideFloat) : true;
}
function* calls(node) {
  if (node.type === 'call') yield node;
  const inner = [...(node.parts ?? []), ...(node.items ?? []), ...(node.args ?? [])];
  if (node.type === 'member') inner.push(node.object, node.key);
  for (const child of inner) yield* calls(child);
}
function scan(text) {
  let node;
  try { node = parse(text); } catch { return { broken: true }; }
  const names = functionNames(node);
  return {
    unsupported: [...new Set(names.filter((name) => !isSupported(name)))],
    div: [...calls(node)].some((c) => c.name.toLowerCase() === 'div' && c.args.some(mayHideFloat) && !c.args.some(givesFloat)),
    workflow: names.some((name) => name.toLowerCase() === 'workflow'),
  };
}
process.stdout.write(JSON.stringify(JSON.parse(require('node:fs').readFileSync(0, 'utf8')).map(scan)));
