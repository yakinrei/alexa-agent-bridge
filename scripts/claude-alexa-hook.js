#!/usr/bin/env node
'use strict';

/**
 * Claude Code Stop Hook — Alexa Agent Bridge Notifier.
 *
 * Reads the Claude Code Stop JSON payload on stdin (`last_assistant_message`,
 * `cwd`, `session_id`, `stop_hook_active`) and dispatches a short spoken summary
 * to Voice Monkey via send-alexa.js (detached, hidden, non-blocking).
 *
 * Skips runs started by the Alexa webhook bridge (ALEXA_BRIDGE_ORIGIN=1).
 */

const path = require('node:path');
const { spawn } = require('node:child_process');
const {
  appendLog,
  loadConfig,
  prettifyProjectName,
  isWithinQuietHours,
  summarizeForSpeech,
  formatProtocolSpeech,
} = require('./alexa-lib');

const SEND_SCRIPT = path.join(__dirname, 'send-alexa.js');

function readStdin(maxBytes = 2 * 1024 * 1024) {
  return new Promise((resolve) => {
    const chunks = [];
    let total = 0;
    process.stdin.on('data', (chunk) => {
      if (total < maxBytes) {
        chunks.push(chunk);
        total += chunk.length;
      }
    });
    process.stdin.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    process.stdin.on('error', () => resolve(''));
  });
}

function spawnDetachedSend(payloadObj, dryRun = false) {
  const b64 = Buffer.from(JSON.stringify(payloadObj), 'utf8').toString('base64');
  const args = ['--use-system-ca', SEND_SCRIPT, '--payload-b64', b64];
  if (dryRun) args.push('--dry-run');
  const child = spawn(process.execPath, args, {
    detached: true,
    stdio: 'ignore',
    windowsHide: true,
  });
  child.unref();
}

async function handleClaudeStop(payload, options = {}) {
  if (process.env.ALEXA_BRIDGE_ORIGIN === '1') {
    return { action: 'skip', reason: 'originated_from_bridge' };
  }

  const config = loadConfig();
  if (!config.enabled) return { action: 'skip', reason: 'disabled' };
  if (payload && payload.stop_hook_active === true) {
    return { action: 'skip', reason: 'stop_hook_active' };
  }
  if (isWithinQuietHours(config.quietHours)) {
    return { action: 'skip', reason: 'quiet_hours' };
  }

  const rawMessage = String((payload && payload.last_assistant_message) || '').trim();
  if (!rawMessage) return { action: 'skip', reason: 'no_message' };
  if (config.triggerMode !== 'always' && rawMessage.length < (config.minSummaryChars || 8)) {
    return { action: 'skip', reason: 'too_short' };
  }

  const cwd = String((payload && payload.cwd) || '').trim();
  const rawProject = cwd ? path.basename(cwd.replace(/[\\/]+$/, '')) : 'Claude';
  const baseProject = prettifyProjectName(rawProject || 'Claude', config.projectAliases);
  const displayProject = `${baseProject} Gama`;
  const summary = summarizeForSpeech(rawMessage, config.maxSummaryChars, config.fallbackSummary);
  const speech = formatProtocolSpeech(displayProject, summary, config);

  const dispatchPayload = {
    speech,
    project: displayProject,
    conversationId: String((payload && payload.session_id) || ''),
    useBridgeFirst: false,
  };

  if (options.dryRun) {
    return { action: 'would_send', project: displayProject, summary, speech, dispatchPayload };
  }

  spawnDetachedSend(dispatchPayload, false);
  appendLog('INFO', 'Dispatched Claude Code Stop announcement', {
    sessionId: dispatchPayload.conversationId,
    project: displayProject,
    speech,
  });
  return { action: 'dispatched', project: displayProject, speech };
}

async function main() {
  const dryRun = process.argv.includes('--dry-run');
  try {
    const raw = (await readStdin()).replace(/^\uFEFF/, '');
    if (!raw.trim()) return;
    const payload = JSON.parse(raw);
    const result = await handleClaudeStop(payload, { dryRun });
    if (dryRun) {
      console.log(JSON.stringify(result, null, 2));
    } else if (result.action === 'skip') {
      appendLog('DEBUG', 'Claude Stop hook skipped', { reason: result.reason });
    }
  } catch (err) {
    appendLog('ERROR', 'Claude Stop hook error (failing open)', { error: err?.message || String(err) });
    if (dryRun) {
      console.error(JSON.stringify({ ok: false, error: err?.message || String(err) }));
      process.exitCode = 1;
    }
  }
}

if (require.main === module) {
  main();
}

module.exports = { handleClaudeStop };
