#!/usr/bin/env node
'use strict';

/**
 * Antigravity SessionStart Hook — syncs live ANTIGRAVITY_LS_ADDRESS and
 * ANTIGRAVITY_CSRF_TOKEN into bridge/.env whenever Antigravity restarts on a
 * new port/token. Fails open and never logs token values.
 */

const { syncAntigravityEnvToBridge } = require('./alexa-lib');

function main() {
  try {
    syncAntigravityEnvToBridge();
  } catch {
    // Always fail open.
  }
  process.stdout.write('{}');
}

if (require.main === module) {
  main();
}
