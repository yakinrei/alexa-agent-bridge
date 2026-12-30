#!/usr/bin/env node
'use strict';

/**
 * CLI and detached background dispatcher for Alexa Agent Bridge notifier.
 *
 * Examples:
 *   node send-alexa.js --project "My App" --summary "Build succeeded."
 *   node send-alexa.js --project "Sites" --summary "Deploy finished." --dry-run
 *   node send-alexa.js --raw "Voice test from Alexa Agent Bridge."
 *   node send-alexa.js --status
 *   node send-alexa.js --enable | --disable
 *   node send-alexa.js --mode execution|always
 *   node send-alexa.js --alias "MY_APP=My App"
 *   node send-alexa.js --logs 30
 */

const fs = require('node:fs');
const { spawnSync } = require('node:child_process');
const {
  CONFIG_PATH,
  LOG_PATH,
  appendLog,
  loadConfig,
  saveConfig,
  loadVoiceMonkeyCredentials,
  loadTtsSettings,
  prettifyProjectName,
  formatProtocolSpeech,
  sendViaBridge,
  sendAnnouncement,
} = require('./alexa-lib');

function maybeReexecWithSystemCa(opts) {
  const needsNetwork = !opts.dryRun && (opts.payloadB64 || opts.raw || opts.project || opts.summary);
  if (!needsNetwork) return false;
  if (process.env.ALEXA_NOTIFIER_SYSCA === '1') return false;
  if (process.execArgv.includes('--use-system-ca')) return false;
  const res = spawnSync(process.execPath, ['--use-system-ca', ...process.argv.slice(1)], {
    stdio: 'inherit',
    env: { ...process.env, ALEXA_NOTIFIER_SYSCA: '1' },
  });
  process.exitCode = typeof res.status === 'number' ? res.status : 1;
  return true;
}

function parseArgs(argv) {
  const opts = {
    project: '',
    summary: '',
    raw: '',
    payloadB64: '',
    dryRun: false,
    status: false,
    enable: false,
    disable: false,
    mode: '',
    alias: '',
    logs: 0,
  };

  for (let i = 2; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--project') opts.project = argv[++i] || '';
    else if (arg === '--summary') opts.summary = argv[++i] || '';
    else if (arg === '--raw') opts.raw = argv[++i] || '';
    else if (arg === '--payload-b64') opts.payloadB64 = argv[++i] || '';
    else if (arg === '--dry-run') opts.dryRun = true;
    else if (arg === '--status') opts.status = true;
    else if (arg === '--enable') opts.enable = true;
    else if (arg === '--disable') opts.disable = true;
    else if (arg === '--mode') opts.mode = argv[++i] || '';
    else if (arg === '--alias') opts.alias = argv[++i] || '';
    else if (arg === '--logs') opts.logs = Number(argv[++i] || '20');
  }
  return opts;
}

function readTailLogs(count) {
  if (!fs.existsSync(LOG_PATH)) return [];
  const lines = fs.readFileSync(LOG_PATH, 'utf8').split(/\r?\n/).filter(Boolean);
  return lines.slice(-Math.max(1, count));
}

async function deliverSpeech({ speech, project, conversationId, useBridgeFirst, dryRun, config }) {
  const creds = loadVoiceMonkeyCredentials(config);
  const tts = loadTtsSettings(config);

  if (dryRun) {
    console.log(
      JSON.stringify(
        {
          dryRun: true,
          speech,
          chars: speech.length,
          ttsProvider: tts.provider,
          alexaRemoteUrl: tts.alexaRemoteUrl,
          fallbackWindows: tts.fallbackWindows,
          transport: useBridgeFirst && config.bridgeNotifyUrl
            ? `bridge -> ${tts.provider}`
            : tts.provider,
          credentialsConfigured: Boolean(creds.token && creds.device),
          credentialsSource: creds.source,
        },
        null,
        2
      )
    );
    return;
  }

  if (useBridgeFirst && config.bridgeNotifyUrl) {
    try {
      const res = await sendViaBridge(config.bridgeNotifyUrl, {
        text: speech,
        conversationId,
        project,
        notifySecret: creds.notifySecret,
      });
      appendLog('INFO', 'Sent announcement via bridge', {
        project,
        chars: speech.length,
        speech,
      });
      console.log(JSON.stringify({ ok: true, transport: res.transport, speech }));
      return;
    } catch (bridgeErr) {
      appendLog('WARN', 'Bridge unreachable, falling back to direct TTS', {
        error: bridgeErr.message,
      });
    }
  }

  const res = await sendAnnouncement(speech, config, creds);
  appendLog('INFO', 'Sent announcement', {
    project,
    transport: res.transport,
    chars: speech.length,
    speech,
  });
  console.log(JSON.stringify({ ok: true, transport: res.transport, speech }));
}

async function main() {
  const opts = parseArgs(process.argv);
  if (maybeReexecWithSystemCa(opts)) return;
  const config = loadConfig();

  if (opts.enable) {
    config.enabled = true;
    saveConfig(config);
    console.log(JSON.stringify({ ok: true, enabled: true, configPath: CONFIG_PATH }));
    return;
  }

  if (opts.disable) {
    config.enabled = false;
    saveConfig(config);
    console.log(JSON.stringify({ ok: true, enabled: false, configPath: CONFIG_PATH }));
    return;
  }

  if (opts.mode) {
    const mode = opts.mode.toLowerCase();
    if (mode !== 'execution' && mode !== 'always') {
      console.error('Invalid --mode. Use "execution" or "always".');
      process.exitCode = 1;
      return;
    }
    config.triggerMode = mode;
    saveConfig(config);
    console.log(JSON.stringify({ ok: true, triggerMode: mode, configPath: CONFIG_PATH }));
    return;
  }

  if (opts.alias) {
    const eq = opts.alias.indexOf('=');
    if (eq <= 0) {
      console.error('Invalid --alias. Use "RAW_NAME=Spoken Name".');
      process.exitCode = 1;
      return;
    }
    const key = opts.alias.slice(0, eq).trim();
    const val = opts.alias.slice(eq + 1).trim();
    config.projectAliases = config.projectAliases || {};
    if (val) {
      config.projectAliases[key] = val;
    } else {
      delete config.projectAliases[key];
    }
    saveConfig(config);
    console.log(JSON.stringify({ ok: true, projectAliases: config.projectAliases }));
    return;
  }

  if (opts.logs > 0) {
    for (const line of readTailLogs(opts.logs)) {
      console.log(line);
    }
    return;
  }

  if (opts.status) {
    const creds = loadVoiceMonkeyCredentials(config);
    const tts = loadTtsSettings(config);
    console.log(
      JSON.stringify(
        {
          enabled: config.enabled,
          triggerMode: config.triggerMode,
          speechTemplate: config.speechTemplate,
          maxSummaryChars: config.maxSummaryChars,
          skipSubagents: config.skipSubagents,
          skipBridgeConversations: config.skipBridgeConversations,
          quietHours: config.quietHours,
          projectAliases: config.projectAliases,
          tts: tts,
          voicemonkey: {
            configured: Boolean(creds.token && creds.device),
            apiVersion: creds.apiVersion,
            tokenLength: creds.token ? creds.token.length : 0,
            deviceLength: creds.device ? creds.device.length : 0,
            source: creds.source,
          },
          configPath: CONFIG_PATH,
          logPath: LOG_PATH,
          recentLogs: readTailLogs(5),
        },
        null,
        2
      )
    );
    return;
  }

  if (opts.payloadB64) {
    const decoded = JSON.parse(Buffer.from(opts.payloadB64, 'base64').toString('utf8'));
    await deliverSpeech({
      speech: decoded.speech,
      project: decoded.project || '',
      conversationId: decoded.conversationId || '',
      useBridgeFirst: Boolean(decoded.useBridgeFirst),
      dryRun: opts.dryRun,
      config,
    });
    return;
  }

  let speech = '';
  let project = '';
  if (opts.raw) {
    speech = opts.raw.trim();
  } else if (opts.project || opts.summary) {
    project = prettifyProjectName(opts.project || 'Antigravity', config.projectAliases);
    speech = formatProtocolSpeech(project, opts.summary || config.fallbackSummary, config);
  } else {
    console.error(
      'Usage: node send-alexa.js [--project NAME --summary TEXT | --raw TEXT | --status | --enable | --disable | --mode execution|always | --alias "KEY=Value" | --logs N] [--dry-run]'
    );
    process.exitCode = 1;
    return;
  }

  await deliverSpeech({
    speech,
    project,
    conversationId: '',
    useBridgeFirst: false,
    dryRun: opts.dryRun,
    config,
  });
}

main().catch((err) => {
  const detail = err && err.cause ? `${err.message} (${err.cause.code || err.cause.message || err.cause})` : (err ? err.message : String(err));
  appendLog('ERROR', 'send-alexa failed', { error: detail });
  console.error(JSON.stringify({ ok: false, error: detail }));
  process.exitCode = 1;
});
