#!/usr/bin/env node
'use strict';

/**
 * OpenAI Codex CLI / Desktop Notify Hook — Alexa Agent Bridge Notifier.
 *
 * Configured via `notify` in ~/.codex/config.toml. Codex passes the event JSON
 * as the final CLI argument. Supports chaining an existing notifier command
 * (e.g., Codex's built-in `codex-computer-use.exe turn-ended`):
 *
 *   notify = ["node", "--use-system-ca", "<path>/codex-alexa-notifier.js", "--chain", "<origExe>", "<origArg>"]
 *
 * Skips Alexa announcements for runs started by the Alexa webhook bridge
 * (ALEXA_BRIDGE_ORIGIN=1) while still forwarding to any chained command.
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

function parseArgs(argv) {
  const dryRun = argv.includes('--dry-run');
  const filtered = argv.slice(2).filter((a) => a !== '--dry-run');
  let jsonArg = '';
  let chainCmd = [];

  const chainIdx = filtered.indexOf('--chain');
  if (chainIdx !== -1 && filtered.length >= chainIdx + 2) {
    jsonArg = filtered[filtered.length - 1];
    chainCmd = filtered.slice(chainIdx + 1, filtered.length - 1);
  } else if (filtered.length > 0) {
    jsonArg = filtered[filtered.length - 1];
  }

  return { dryRun, jsonArg, chainCmd };
}

function forwardChained(chainCmd, jsonArg) {
  if (!chainCmd.length || !chainCmd[0]) return;
  try {
    const child = spawn(chainCmd[0], [...chainCmd.slice(1), jsonArg], {
      detached: true,
      stdio: 'ignore',
      windowsHide: true,
    });
    child.unref();
  } catch (err) {
    appendLog('WARN', 'Failed to forward Codex chained notify command', { error: err?.message || String(err) });
  }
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

async function handleCodexNotify(payload, options = {}) {
  if (process.env.ALEXA_BRIDGE_ORIGIN === '1') {
    return { action: 'skip', reason: 'originated_from_bridge' };
  }
  if (!payload || payload.type !== 'agent-turn-complete') {
    return { action: 'skip', reason: `event_${payload?.type || 'unknown'}` };
  }

  const config = loadConfig();
  if (!config.enabled) return { action: 'skip', reason: 'disabled' };
  if (isWithinQuietHours(config.quietHours)) {
    return { action: 'skip', reason: 'quiet_hours' };
  }

  const rawMessage = String(payload['last-assistant-message'] || '').trim();
  if (!rawMessage) return { action: 'skip', reason: 'no_message' };
  if (config.triggerMode !== 'always' && rawMessage.length < (config.minSummaryChars || 8)) {
    return { action: 'skip', reason: 'too_short' };
  }

  const cwd = String(payload.cwd || '').trim();
  const rawProject = cwd ? path.basename(cwd.replace(/[\\/]+$/, '')) : 'Codex';
  const baseProject = prettifyProjectName(rawProject || 'Codex', config.projectAliases);
  const displayProject = `${baseProject} Ômega`;
  const summary = summarizeForSpeech(rawMessage, config.maxSummaryChars, config.fallbackSummary);
  const speech = formatProtocolSpeech(displayProject, summary, config);

  const dispatchPayload = {
    speech,
    project: displayProject,
    conversationId: String(payload['thread-id'] || ''),
    useBridgeFirst: false,
  };

  if (options.dryRun) {
    return { action: 'would_send', project: displayProject, summary, speech, dispatchPayload };
  }

  spawnDetachedSend(dispatchPayload, false);
  appendLog('INFO', 'Dispatched Codex notify announcement', {
    threadId: dispatchPayload.conversationId,
    project: displayProject,
    speech,
  });
  return { action: 'dispatched', project: displayProject, speech };
}

async function main() {
  const { dryRun, jsonArg, chainCmd } = parseArgs(process.argv);
  if (!dryRun && chainCmd.length && jsonArg) {
    forwardChained(chainCmd, jsonArg);
  }
  if (!jsonArg) return;

  try {
    const payload = JSON.parse(jsonArg);
    const result = await handleCodexNotify(payload, { dryRun });
    if (dryRun) {
      console.log(JSON.stringify(result, null, 2));
    } else if (result.action === 'skip') {
      appendLog('DEBUG', 'Codex notify skipped', { reason: result.reason });
    }
  } catch (err) {
    appendLog('ERROR', 'Codex notify error (failing open)', { error: err?.message || String(err) });
    if (dryRun) {
      console.error(JSON.stringify({ ok: false, error: err?.message || String(err) }));
      process.exitCode = 1;
    }
  }
}

if (require.main === module) {
  main();
}

module.exports = { handleCodexNotify };
