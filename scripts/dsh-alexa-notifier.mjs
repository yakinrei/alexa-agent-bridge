/**
 * DeepSeek Harness (dsh) Cordis Plugin — Alexa Agent Bridge Notifier.
 *
 * Listens to `agent/turn-stopping` inside dsh Desktop / Web / TUI and speaks a
 * short completion summary via Voice Monkey using the shared alexa-agent-bridge
 * config, credentials, quietHours, projectAliases, and markdown cleaner.
 *
 * Skips runs started by the Alexa webhook bridge (ALEXA_BRIDGE_ORIGIN=1) so
 * there are never duplicate announcements on the Echo.
 */

import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const require = createRequire(import.meta.url);

const {
  appendLog,
  loadConfig,
  loadVoiceMonkeyCredentials,
  prettifyProjectName,
  isWithinQuietHours,
  summarizeForSpeech,
  formatProtocolSpeech,
  sendViaVoiceMonkey,
} = require('./alexa-lib.js');

export const name = 'alexa-agent-bridge-notifier';

function extractLastAssistantText(events, turnNumber) {
  let lastText = '';
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const ev = events[i];
    if (!ev || ev.type !== 'assistant/message') continue;
    if (typeof turnNumber === 'number' && typeof ev.data?.turn === 'number' && ev.data.turn !== turnNumber) {
      continue;
    }
    const content = ev.data?.message?.content;
    if (!Array.isArray(content)) continue;
    const textParts = content
      .filter((item) => item && item.type === 'text' && typeof item.text === 'string')
      .map((item) => item.text.trim())
      .filter(Boolean);
    if (textParts.length > 0) {
      lastText = textParts.join(' ');
      break;
    }
  }
  return lastText;
}

function countTurnToolCalls(events, turnNumber) {
  let count = 0;
  for (const ev of events) {
    if (!ev) continue;
    const evTurn = ev.data?.turn;
    if (typeof turnNumber === 'number' && typeof evTurn === 'number' && evTurn !== turnNumber) {
      continue;
    }
    const type = String(ev.type || '');
    if (type === 'tool/call' || type === 'tool/result' || type === 'tool_call') {
      count += 1;
      continue;
    }
    if (type === 'assistant/message' && Array.isArray(ev.data?.message?.content)) {
      for (const part of ev.data.message.content) {
        if (part && (part.type === 'toolCall' || part.type === 'tool_call' || part.type === 'tool-call')) {
          count += 1;
        }
      }
    }
  }
  return count;
}

export function apply(ctx) {
  if (process.env.ALEXA_BRIDGE_ORIGIN === '1') {
    return;
  }

  const dryRun = process.env.ALEXA_DSH_DRY_RUN === '1';

  ctx.on('agent/turn-stopping', (payload) => {
    try {
      if (payload?.signal?.aborted) return;

      const config = loadConfig();
      if (!config.enabled) return;
      if (isWithinQuietHours(config.quietHours)) return;

      const agent = payload?.agent || {};
      const session = agent.session || {};
      const events = Array.isArray(session.log) ? session.log : [];
      const turnNumber = typeof payload?.turn === 'number' ? payload.turn : undefined;

      // Skip nested subagents when possible.
      if (config.skipSubagents && session.header?.parentSessionId) {
        return;
      }

      const rawText = extractLastAssistantText(events, turnNumber);
      if (!rawText) return;

      const toolCount = countTurnToolCalls(events, turnNumber);
      // In execution mode, announce turns that executed tools or produced substantive answers.
      if (config.triggerMode !== 'always' && toolCount === 0 && rawText.length < 40) {
        appendLog('DEBUG', 'dsh notifier skipped (short chat turn without tools)', {
          turn: turnNumber,
          chars: rawText.length,
        });
        return;
      }

      const cwd = String(session.header?.cwd || '').trim();
      const rawProject = cwd ? path.basename(cwd.replace(/[\\/]+$/, '')) : 'DeepSeek';
      const baseProject = prettifyProjectName(rawProject || 'DeepSeek', config.projectAliases);
      const displayProject = `${baseProject} Delta`;

      const summary = summarizeForSpeech(rawText, config.maxSummaryChars, config.fallbackSummary);
      const speech = formatProtocolSpeech(displayProject, summary, config);

      const dispatchPayload = {
        speech,
        project: displayProject,
        conversationId: String(session.header?.id || ''),
        useBridgeFirst: false,
      };

      if (dryRun) {
        console.error('[ALEXA_DSH_DRY_RUN]', JSON.stringify(dispatchPayload));
        return;
      }

      // Send asynchronously in-process so it never blocks dsh or spawns Electron windows.
      const creds = loadVoiceMonkeyCredentials(config);
      void sendViaVoiceMonkey(speech, config, creds)
        .then((res) => {
          appendLog('INFO', 'Sent dsh turn-stopping announcement via Voice Monkey', {
            sessionId: session.header?.id || '',
            turn: turnNumber,
            project: displayProject,
            toolCount,
            transport: res.transport,
            speech,
          });
        })
        .catch((err) => {
          const detail = err?.cause
            ? `${err.message} (${err.cause.code || err.cause.message || err.cause})`
            : err?.message || String(err);
          appendLog('ERROR', 'dsh Voice Monkey dispatch failed', {
            project: displayProject,
            error: detail,
          });
        });
    } catch (err) {
      appendLog('ERROR', 'dsh notifier error (failing open)', { error: err?.message || String(err) });
    }
  });
}
