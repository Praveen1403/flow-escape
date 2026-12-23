'use strict';
// Runs one top-level action of a flow, with everything inside it, for an Airflow task. engine.js decides what runs,
// exactly as in Node-RED; here the wires are followed in a queue instead. Talks to Python in lines of JSON:
// reads the job, asks {"call", "inputs"} for each connector action, and ends with {"done"} or {"stopped"}.

const readline = require('node:readline');
const { create } = require('./engine.js');

const lines = readline.createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const read = async () => JSON.parse((await lines.next()).value);
const say = (message) => process.stdout.write(`${JSON.stringify(message)}\n`);
const dict = (from = {}) => Object.assign(Object.create(null), from);

async function handler(name, inputs) {
  say({ call: name, inputs });
  const reply = await read();
  if (Object.hasOwn(reply, 'error')) throw Object.assign(new Error(reply.error), { status: reply.status });
  return reply.outputs;
}

async function main() {
  const job = await read();
  const records = dict();
  let ended = null;
  let stopped = null;
  const node = {
    status() {},
    log: (text) => say({ log: text }),
    warn: (text) => say({ log: text }),
    error: (text) => { stopped = text; },
  };
  const engine = create({ onRecord: (entry) => { records[entry.name] = entry; }, onEnd: (report) => { ended = report; } });
  const started = engine.start(node, { payload: {} }, job.trigger, (key) => job.settings[key]);
  if (stopped) return say({ stopped });
  if (!started[0].length) return say({ done: { started: false } });

  const id = started[0][0].flowescape.run;
  const run = engine.runs.get(id);
  run.workflow.run = { ...run.workflow.run, id: job.run, name: job.run };
  Object.assign(run.trigger, { startTime: job.startTime, endTime: job.startTime });
  const { actions = {}, variables = {}, results = {}, runAfter = {} } = job.state;
  Object.assign(run.actions, actions);
  Object.assign(run.variables, variables);
  Object.assign(run.results, results);
  Object.assign(run.runAfter, runAfter);
  const before = dict(Object.fromEntries(Object.entries(variables).map(([name, v]) => [name, JSON.stringify(v)])));

  const queue = job.deliver.map(([target, from]) => [target, { flowescape: { run: id, from } }]);
  let finished = null;
  for (let at = 0; at < queue.length && !stopped; at++) {
    const [target, msg] = queue[at];
    if (!Object.hasOwn(job.nodes, target)) continue; // the next action belongs to another task
    const [call, spec, wires] = job.nodes[target];
    let out;
    if (call === 'run') {
      const fake = job.handlers.includes(spec.name) ? (inputs) => handler(spec.name, inputs) : null;
      out = await engine.run(node, msg, spec, fake);
    } else out = engine[call](node, msg, spec);
    if (call === 'finish') { finished = out ?? finished; continue; }
    [out].flat().forEach((token, port) => { if (token) for (const next of wires[port]) queue.push([next, token]); });
  }
  if (stopped) return say({ stopped });

  // Other tasks read this from Airflow's database, so inputs and error texts do not keep a setting's value.
  const inJson = (value) => JSON.stringify(value).slice(1, -1);
  for (const entry of Object.values(records)) {
    const text = JSON.stringify(entry.inputs);
    if (run.secrets.some((secret) => text.includes(inJson(secret)))) entry.inputs = null;
    if (entry.error) entry.error.message = run.secrets.reduce((all, secret) => all.replaceAll(secret, '***'), entry.error.message);
  }
  const changed = Object.entries(run.variables).filter(([name, v]) => JSON.stringify(v) !== before[name]);
  say({
    done: {
      started: true,
      actions: records,
      variables: Object.fromEntries(changed),
      results: { ...run.results },
      runAfter: Object.fromEntries(Object.keys(records).map((name) => [name, run.runAfter[name]])),
      terminated: ended && !finished ? { status: ended.status, error: ended.error } : null,
      report: finished?.payload ?? null,
    },
  });
}

// Exit only once the reply is out: a timer left by a flow must not keep the process alive.
main().then(() => process.stdout.write('', () => process.exit(0)), () => process.exit(1));
