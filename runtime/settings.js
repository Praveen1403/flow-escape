'use strict';
// Node-RED settings for converted flows. In your own Node-RED, copy the functionGlobalContext part to its settings.js:
// Function nodes cannot require() a local file, and this is the documented way to give them one.
module.exports = {
  uiHost: '127.0.0.1',
  uiPort: process.env.PORT || 1880,
  flowFile: 'flows.json',
  functionGlobalContext: { flowescape: require('./engine.js').create() },
  functionExternalModules: false,
  telemetry: { enabled: false, updateNotification: false },
};
