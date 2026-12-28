#!/usr/bin/env node
'use strict';

/**
 * Antigravity Stop Lifecycle Hook — Alexa Agent Bridge Notifier.
 *
 * Reads the Antigravity Stop protojson payload on stdin, skips conversations
 * originated by the Alexa bridge (avoiding duplicate announcements), and spawns
 * send-alexa.js detached so the agent loop never blocks.
 *
 * Always emits {"decision":"allow"} on stdout so it never traps or blocks stops.
 */

const path = require('node:path');
const { spawn } = require('node:child_process');
const {
  appendLog,
  loadConfig,
  readConversationMeta,
  resolveProjectName,
  isWithinQuietHours,
  summarizeForSpeech,
  formatProtocolSpeech,
  parseTranscriptJsonl,
  detectAlexaBridgeOrigin,
  analyzeLastTurn,
  loadState,
  saveState,
  syncAntigravityEnvToBridge,
} = require('./alexa-lib');

const SEND_SCRIPT = path.join(__dirname, 'send-alexa.js');

function allowStop() {
  process.stdout.write(JSON.stringify({ decision: 'allow' }));
}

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
    process.stdin.on('end', () => {
      resolve(Buffer.concat(chunks).toString('utf8'));
    });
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

async function handleStopPayload(payload, options = {}) {
  const config = loadConfig();

  if (!config.enabled) {
    return { action: 'skip', reason: 'disabled' };
  }

  if (payload.fullyIdle === false) {
    return { action: 'skip', reason: 'not_fully_idle' };
  }

  const termReason = String(payload.terminationReason || 'NO_TOOL_CALL');
  const isNormalDone = termReason === 'NO_TOOL_CALL' || termReason === '';
  const isErrorDone = termReason === 'ERROR' && config.notifyOnError;
  if (!isNormalDone && !isErrorDone) {
    return { action: 'skip', reason: `termination_${termReason}` };
  }

  if (isWithinQuietHours(config.quietHours)) {
    return { action: 'skip', reason: 'quiet_hours' };
  }

  const conversationId = String(payload.conversationId || '').trim();
  const convMeta = readConversationMeta(conversationId);

  if (config.skipSubagents && (convMeta.parentConversationId || convMeta.nestingDepth > 0)) {
    return { action: 'skip', reason: 'subagent' };
  }

  if (config.skipSidecars && convMeta.isSidecar) {
    return { action: 'skip', reason: 'sidecar' };
  }

  const entries = parseTranscriptJsonl(payload.transcriptPath);
  const bridgeInfo = detectAlexaBridgeOrigin(entries);

  // Deduplication rule: conversations originated by Alexa are announced solely by the bridge.
  if (config.skipBridgeConversations !== false && bridgeInfo.fromBridge) {
    return { action: 'skip', reason: 'originated_from_bridge' };
  }

  const state = loadState();
  const prev = conversationId && state.conversations ? state.conversations[conversationId] : null;
  const lastNotifiedStep = prev && typeof prev.stepIndex === 'number' ? prev.stepIndex : -1;

  const turn = analyzeLastTurn(entries, lastNotifiedStep);
  if (!turn) {
    return { action: 'skip', reason: 'no_final_response' };
  }

  if (turn.finalStepIndex <= lastNotifiedStep) {
    return { action: 'skip', reason: 'already_notified_step' };
  }

  if (turn.alreadyNotifiedInTurn) {
    return { action: 'skip', reason: 'already_notified_in_turn' };
  }

  if (config.triggerMode !== 'always') {
    const hasExecution = turn.executionToolCount >= 1;
    const hasResearch = turn.inspectionToolCount >= 2;
    if (!hasExecution && !hasResearch) {
      return {
        action: 'skip',
        reason: 'no_execution_tools',
        counts: { exec: turn.executionToolCount, inspect: turn.inspectionToolCount },
      };
    }
    if (!hasExecution && config.skipQuestionEndingsWithoutExecution && turn.endsWithQuestion) {
      return { action: 'skip', reason: 'clarifying_question_only' };
    }
  }

  const projectName = resolveProjectName({
    explicitProject: bridgeInfo.bridgeProject || '',
    conversationMeta: convMeta,
    workspacePaths: payload.workspacePaths,
    cwd: payload.cwd,
    config,
  });

  const summary = isErrorDone
    ? 'Execution stopped with an error.'
    : summarizeForSpeech(turn.rawContent, config.maxSummaryChars, config.fallbackSummary);

  const speech = formatProtocolSpeech(projectName, summary, config);

  if (!options.dryRun && conversationId) {
    state.conversations = state.conversations || {};
    state.conversations[conversationId] = {
      stepIndex: turn.finalStepIndex,
      timestamp: Date.now(),
      project: projectName,
    };
    saveState(state);
  }

  const dispatchPayload = {
    speech,
    project: projectName,
    conversationId: bridgeInfo.bridgeTagId || conversationId,
    useBridgeFirst: bridgeInfo.fromBridge,
  };

  if (options.dryRun) {
    return {
      action: 'would_send',
      project: projectName,
      summary,
      speech,
      dispatchPayload,
      counts: { exec: turn.executionToolCount, inspect: turn.inspectionToolCount },
    };
  }

  spawnDetachedSend(dispatchPayload, false);
  appendLog('INFO', 'Dispatched Alexa Stop hook announcement', {
    conversationId,
    stepIndex: turn.finalStepIndex,
    project: projectName,
    execTools: turn.executionToolCount,
    inspectTools: turn.inspectionToolCount,
    fromBridge: bridgeInfo.fromBridge,
    speech,
  });

  return { action: 'dispatched', project: projectName, speech };
}

async function main() {
  const dryRun = process.argv.includes('--dry-run');
  try {
    if (!dryRun) {
      syncAntigravityEnvToBridge();
    }
    const raw = (await readStdin()).replace(/^\uFEFF/, '');
    if (!raw.trim()) {
      allowStop();
      return;
    }
    const payload = JSON.parse(raw);
    const result = await handleStopPayload(payload, { dryRun });

    if (dryRun) {
      console.log(JSON.stringify(result, null, 2));
      return;
    }

    if (result.action === 'skip') {
      appendLog('DEBUG', 'Stop hook skipped', {
        conversationId: payload.conversationId || '',
        reason: result.reason,
      });
    }
  } catch (err) {
    appendLog('ERROR', 'Stop hook error (failing open)', { error: err.message });
    if (dryRun) {
      console.error(JSON.stringify({ ok: false, error: err.message }));
      process.exitCode = 1;
      return;
    }
  }

  if (!dryRun) {
    allowStop();
  }
}

if (require.main === module) {
  main();
}

module.exports = {
  handleStopPayload,
};
