'use strict';
// Node-RED settings for tests: no request leaves this computer, and each finished run is printed for the test to read.
const settings = require('../runtime/settings.js');
const { create } = require('../runtime/engine.js');

async function fetchLocalOnly(url, options) {
  const { hostname } = new URL(url);
  if (hostname === '127.0.0.1') return fetch(url, options);
  if (hostname === 'login.microsoftonline.com') return Response.json({ access_token: `fake-token-for-${options.body.get('client_id')}` });
  throw new Error('blocked by the test');
}
const traces = new Map();
const onRecord = ({ name, status, inputs, outputs }, run) => {
  traces.set(run, [...(traces.get(run) ?? []), { name, status, inputs, outputs }]);
};
const onEnd = (report) => {
  console.log(`\nRUN ${JSON.stringify({ ...report, trace: traces.get(report.run) ?? [] })}`);
  traces.delete(report.run);
};

module.exports = {
  ...settings,
  functionGlobalContext: { flowescape: create({ fetch: fetchLocalOnly, onEnd, onRecord }) },
  editorTheme: { tours: false },
};
