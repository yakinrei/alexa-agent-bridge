'use strict';

/**
 * Shared helpers for Alexa Agent Bridge (Antigravity Plugin).
 * Zero external dependencies — Node.js 22+ stdlib only (built-in fetch & node:sqlite).
 */

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const { fileURLToPath } = require('node:url');

const PLUGIN_ROOT = path.resolve(__dirname, '..');
const CONFIG_PATH = path.join(PLUGIN_ROOT, 'config.json');
const LOCAL_ENV_PATH = path.join(PLUGIN_ROOT, '.env');
const BRIDGE_ENV_PATH = path.join(PLUGIN_ROOT, 'bridge', '.env');
const LOG_DIR = path.join(PLUGIN_ROOT, 'logs');
const LOG_PATH = path.join(LOG_DIR, 'notifier.log');
const STATE_DIR = path.join(PLUGIN_ROOT, 'state');
const STATE_PATH = path.join(STATE_DIR, 'last_notified.json');

const ANTIGRAVITY_DIR = path.join(os.homedir(), '.gemini', 'antigravity');
const SUMMARIES_DB_PATH = path.join(ANTIGRAVITY_DIR, 'conversation_summaries.db');
const PROJECTS_CONFIG_DIR = path.join(os.homedir(), '.gemini', 'config', 'projects');

const DEFAULT_CONFIG = {
  enabled: true,
  triggerMode: 'execution', // 'execution' | 'always'
  speechTemplate: 'Protocol {project} complete. {summary}',
  fallbackSummary: 'Task completed.',
  minSummaryChars: 8,
  maxSummaryChars: 240,
  skipSubagents: true,
  skipSidecars: true,
  skipQuestionEndingsWithoutExecution: true,
  skipBridgeConversations: true,
  notifyOnError: false,
  voicemonkeyEnvPath: './bridge/.env',
  bridgeNotifyUrl: 'http://127.0.0.1:8787/notify',
  voice: '',
  language: '',
  chime: '',
  quietHours: {
    enabled: false,
    start: '23:00',
    end: '07:00',
  },
  projectAliases: {},
};

const KNOWN_ACRONYMS = new Set([
  'AI', 'API', 'APP', 'CLI', 'CPU', 'CSS', 'CSV', 'DB', 'DNS', 'DOM',
  'DTO', 'E2E', 'FPS', 'GPU', 'GPT', 'HTML', 'HTTP', 'HTTPS', 'IDE',
  'IOS', 'JSON', 'JWT', 'LLM', 'MCP', 'ML', 'OCR', 'ORM', 'PDF', 'PNG',
  'QA', 'RAG', 'REST', 'RPG', 'SDD', 'SDK', 'SEO', 'SQL', 'SSH', 'SSL',
  'SVG', 'TCP', 'TLS', 'TTS', 'UI', 'URI', 'URL', 'USB', 'UX', 'VM',
  'VPN', 'XML', 'YAML',
]);

const GENERIC_DIR_NAMES = new Set([
  '', '.', '..', 'users', 'user', 'home', 'documents', 'documentos',
  'downloads', 'desktop', 'scratch', 'tmp', 'temp', 'antigravity',
]);

const EXECUTION_TOOLS = new Set([
  'run_command',
  'write_file',
  'write_to_file',
  'edit_file',
  'replace_file_content',
  'multi_replace_file_content',
  'invoke_subagent',
  'run_workflow',
  'call_mcp_tool',
  'swarm',
  'schedule',
  'send_message',
  'manage_task',
  'browser_subagent',
  'generate_image',
]);

const INSPECTION_TOOLS = new Set([
  'read_file',
  'view_file',
  'view_file_outline',
  'view_code_item',
  'grep_search',
  'find_by_name',
  'list_dir',
  'search_web',
  'read_url_content',
  'read_resource',
  'list_resources',
]);

const META_TOOLS = new Set([
  'update_focus',
  'update_steps',
  'ask_question',
  'search_marketplace',
  'list_plugin_accounts',
  'notify_user',
]);

function ensureDir(dirPath) {
  fs.mkdirSync(dirPath, { recursive: true });
}

function appendLog(level, message, meta) {
  try {
    ensureDir(LOG_DIR);
    const ts = new Date().toISOString();
    const extra = meta ? ` ${JSON.stringify(meta)}` : '';
    fs.appendFileSync(LOG_PATH, `${ts} [${level}] ${message}${extra}\n`, 'utf8');
    const stat = fs.statSync(LOG_PATH);
    if (stat.size > 256 * 1024) {
      const content = fs.readFileSync(LOG_PATH, 'utf8');
      const lines = content.split(/\r?\n/);
      const trimmed = lines.slice(-400).join('\n') + '\n';
      fs.writeFileSync(LOG_PATH, trimmed, 'utf8');
    }
  } catch {
    // Logging must never crash the hook.
  }
}

function loadConfig() {
  try {
    if (fs.existsSync(CONFIG_PATH)) {
      const raw = fs.readFileSync(CONFIG_PATH, 'utf8').replace(/^\uFEFF/, '');
      const parsed = JSON.parse(raw);
      return {
        ...DEFAULT_CONFIG,
        ...parsed,
        quietHours: {
          ...DEFAULT_CONFIG.quietHours,
          ...(parsed.quietHours && typeof parsed.quietHours === 'object' ? parsed.quietHours : {}),
        },
        projectAliases: {
          ...DEFAULT_CONFIG.projectAliases,
          ...(parsed.projectAliases && typeof parsed.projectAliases === 'object' ? parsed.projectAliases : {}),
        },
      };
    }
  } catch (err) {
    appendLog('WARN', 'Failed to parse config.json, using defaults', { error: err.message });
  }
  return { ...DEFAULT_CONFIG };
}

function saveConfig(config) {
  fs.writeFileSync(CONFIG_PATH, JSON.stringify(config, null, 2) + '\n', 'utf8');
}

function resolveEnvPath(configuredPath) {
  if (!configuredPath) return '';
  return path.isAbsolute(configuredPath)
    ? configuredPath
    : path.resolve(PLUGIN_ROOT, configuredPath);
}

function parseDotenvFile(filePath) {
  const result = {};
  if (!filePath || !fs.existsSync(filePath)) return result;
  try {
    const text = fs.readFileSync(filePath, 'utf8').replace(/^\uFEFF/, '');
    for (const rawLine of text.split(/\r?\n/)) {
      const line = rawLine.trim();
      if (!line || line.startsWith('#')) continue;
      const eq = line.indexOf('=');
      if (eq === -1) continue;
      const key = line.slice(0, eq).trim();
      let val = line.slice(eq + 1).trim();
      if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
        val = val.slice(1, -1);
      }
      if (key) result[key] = val;
    }
  } catch (err) {
    appendLog('WARN', 'Failed to read dotenv file', { filePath, error: err.message });
  }
  return result;
}

function loadVoiceMonkeyCredentials(config) {
  const configuredEnvPath = resolveEnvPath(config.voicemonkeyEnvPath);
  const externalEnv = configuredEnvPath ? parseDotenvFile(configuredEnvPath) : {};
  const bridgeEnv = configuredEnvPath === BRIDGE_ENV_PATH ? {} : parseDotenvFile(BRIDGE_ENV_PATH);
  const localEnv = parseDotenvFile(LOCAL_ENV_PATH);
  // Priority: process.env > plugin .env > configured voicemonkeyEnvPath > bridge/.env
  const pick = (key, fallback = '') => {
    const val = process.env[key] || localEnv[key] || externalEnv[key] || bridgeEnv[key] || fallback;
    return String(val || '').trim();
  };

  return {
    token: pick('VOICEMONKEY_TOKEN'),
    device: pick('VOICEMONKEY_DEVICE'),
    apiVersion: pick('VOICEMONKEY_API_VERSION', 'v3').toLowerCase(),
    customUrl: pick('VOICEMONKEY_URL'),
    notifySecret: pick('NOTIFY_SECRET'),
    source: process.env.VOICEMONKEY_TOKEN
      ? 'env'
      : localEnv.VOICEMONKEY_TOKEN
        ? LOCAL_ENV_PATH
        : externalEnv.VOICEMONKEY_TOKEN
          ? configuredEnvPath
          : bridgeEnv.VOICEMONKEY_TOKEN
            ? BRIDGE_ENV_PATH
            : 'unconfigured',
  };
}

function normalizeForLookup(str) {
  return String(str || '')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/[-_./\\]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

function prettifyProjectName(rawName, projectAliases = {}) {
  const trimmed = String(rawName || '').trim();
  if (!trimmed) return 'Antigravity';

  const normInput = normalizeForLookup(trimmed);
  for (const [aliasKey, aliasVal] of Object.entries(projectAliases || {})) {
    if (!aliasVal) continue;
    if (aliasKey.toLowerCase() === trimmed.toLowerCase() || normalizeForLookup(aliasKey) === normInput) {
      return String(aliasVal).trim();
    }
  }

  let spoken = trimmed
    .replace(/[_-]+/g, ' ')
    .replace(/([a-z\u00e0-\u00ff])([A-Z\u00c0-\u00dd])/g, '$1 $2')
    .replace(/([A-Z\u00c0-\u00dd]+)([A-Z\u00c0-\u00dd][a-z\u00e0-\u00ff])/g, '$1 $2')
    .replace(/\s+/g, ' ')
    .trim();

  spoken = spoken
    .split(' ')
    .map((word) => {
      if (word.length >= 4 && /^[A-Z\u00c0-\u00dd0-9]+$/.test(word) && !KNOWN_ACRONYMS.has(word)) {
        return word.charAt(0) + word.slice(1).toLowerCase();
      }
      return word;
    })
    .join(' ');

  return spoken || 'Antigravity';
}

function readConversationMeta(conversationId) {
  const meta = {
    found: false,
    projectId: '',
    projectName: '',
    workspaceName: '',
    parentConversationId: '',
    nestingDepth: 0,
    isSidecar: false,
  };
  if (!conversationId || !fs.existsSync(SUMMARIES_DB_PATH)) {
    return meta;
  }

  let db = null;
  try {
    const { DatabaseSync } = require('node:sqlite');
    db = new DatabaseSync(SUMMARIES_DB_PATH, { readOnly: true });
    const row = db
      .prepare(
        `SELECT project_id, parent_conversation_id, nesting_depth
         FROM conversation_summaries
         WHERE conversation_id = ?
         LIMIT 1`
      )
      .get(conversationId);

    if (row) {
      meta.found = true;
      meta.projectId = String(row.project_id || '').trim();
      meta.parentConversationId = String(row.parent_conversation_id || '').trim();
      meta.nestingDepth = Number(row.nesting_depth || 0);
    }

    const fts = db
      .prepare(
        `SELECT project, workspace
         FROM conversations_fts
         WHERE conversation_id = ? AND (project != '' OR workspace != '')
         LIMIT 1`
      )
      .get(conversationId);
    if (fts) {
      meta.projectName = String(fts.project || '').trim();
      meta.workspaceName = String(fts.workspace || '').trim();
    }
  } catch (err) {
    appendLog('WARN', 'SQLite metadata lookup failed', { error: err.message });
  } finally {
    if (db) {
      try {
        db.close();
      } catch {
        // ignore
      }
    }
  }

  if (meta.projectId && meta.projectId !== 'outside-of-project') {
    const projFile = path.join(PROJECTS_CONFIG_DIR, `${meta.projectId}.json`);
    try {
      if (fs.existsSync(projFile)) {
        const parsed = JSON.parse(fs.readFileSync(projFile, 'utf8').replace(/^\uFEFF/, ''));
        if (parsed.sidecar) {
          meta.isSidecar = true;
        }
        if (typeof parsed.name === 'string' && parsed.name.trim()) {
          meta.projectName = parsed.name.trim();
        }
      }
    } catch {
      // ignore
    }
  }

  return meta;
}

function normalizeWinPath(p) {
  return String(p || '').replace(/\//g, '\\').replace(/\\+$/, '').toLowerCase();
}

function findProjectNameByWorkspacePath(workspacePath) {
  if (!workspacePath || !fs.existsSync(PROJECTS_CONFIG_DIR)) return { name: '', isSidecar: false };
  const targetNorm = normalizeWinPath(workspacePath);
  if (!targetNorm) return { name: '', isSidecar: false };

  try {
    for (const entry of fs.readdirSync(PROJECTS_CONFIG_DIR)) {
      if (!entry.endsWith('.json')) continue;
      const fullPath = path.join(PROJECTS_CONFIG_DIR, entry);
      try {
        const parsed = JSON.parse(fs.readFileSync(fullPath, 'utf8').replace(/^\uFEFF/, ''));
        const resources = parsed?.projectResources?.resources;
        if (!Array.isArray(resources)) continue;
        for (const res of resources) {
          if (!res?.folderUri) continue;
          let folderPath = '';
          try {
            folderPath = fileURLToPath(res.folderUri);
          } catch {
            folderPath = decodeURIComponent(String(res.folderUri).replace(/^file:\/\/\//i, ''));
          }
          if (normalizeWinPath(folderPath) === targetNorm) {
            return {
              name: typeof parsed.name === 'string' ? parsed.name.trim() : '',
              isSidecar: Boolean(parsed.sidecar),
            };
          }
        }
      } catch {
        // ignore bad json
      }
    }
  } catch {
    // ignore
  }
  return { name: '', isSidecar: false };
}

function resolveProjectName({ explicitProject, conversationMeta, workspacePaths, cwd, config }) {
  const aliases = (config && config.projectAliases) || {};
  if (explicitProject && String(explicitProject).trim()) {
    return prettifyProjectName(explicitProject, aliases);
  }
  if (conversationMeta && conversationMeta.projectName) {
    return prettifyProjectName(conversationMeta.projectName, aliases);
  }

  const candidatePaths = [];
  if (Array.isArray(workspacePaths)) {
    for (const wp of workspacePaths) {
      if (wp) candidatePaths.push(String(wp));
    }
  }
  if (cwd) candidatePaths.push(String(cwd));

  for (const p of candidatePaths) {
    const match = findProjectNameByWorkspacePath(p);
    if (match.name) {
      return prettifyProjectName(match.name, aliases);
    }
  }

  if (conversationMeta && conversationMeta.workspaceName) {
    return prettifyProjectName(conversationMeta.workspaceName, aliases);
  }

  for (const p of candidatePaths) {
    const base = path.basename(String(p).replace(/[\\/]+$/, ''));
    if (base && !GENERIC_DIR_NAMES.has(base.toLowerCase())) {
      return prettifyProjectName(base, aliases);
    }
  }

  return 'Antigravity';
}

function isWithinQuietHours(quietHours, now = new Date()) {
  if (!quietHours || !quietHours.enabled) return false;
  const parseHHMM = (str) => {
    const m = /^(\d{1,2}):(\d{2})$/.exec(String(str || '').trim());
    if (!m) return null;
    return Number(m[1]) * 60 + Number(m[2]);
  };
  const start = parseHHMM(quietHours.start);
  const end = parseHHMM(quietHours.end);
  if (start === null || end === null || start === end) return false;
  const current = now.getHours() * 60 + now.getMinutes();
  if (start < end) {
    return current >= start && current < end;
  }
  return current >= start || current < end;
}

function cleanMarkdownForSpeech(rawText) {
  if (!rawText) return '';
  let text = String(rawText);

  text = text.replace(/```[\s\S]*?```/g, '\n__CODE_BLOCK__\n');
  text = text.replace(/~~~[\s\S]*?~~~/g, '\n__CODE_BLOCK__\n');
  text = text.replace(/(?:^|\n)[^\n]*:\s*\n+__CODE_BLOCK__/g, '\n');
  text = text.replace(/__CODE_BLOCK__/g, ' ');

  text = text.replace(/<!--[\s\S]*?-->/g, ' ');
  text = text.replace(/<plugin-card[^>]*>[\s\S]*?<\/plugin-card>/gi, ' ');
  text = text.replace(/<[^>]+>/g, ' ');

  text = text.replace(/!\[[^\]]*\]\([^)]*\)/g, ' ');
  text = text.replace(/\[([^\]]+)\]\(([^)]+)\)/g, '$1');

  const cleanedLines = [];
  for (const rawLine of text.split(/\r?\n/)) {
    let line = rawLine.trim();
    if (!line) {
      cleanedLines.push('');
      continue;
    }
    if (/^\|.*\|$/.test(line) || /^[\s|:-]+$/.test(line)) continue;
    if (/^[-*_]{3,}$/.test(line)) continue;
    line = line.replace(/^>\s*/g, '').replace(/^\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*/i, '');
    if (/^#{1,6}\s+/.test(line)) {
      const headingText = line.replace(/^#{1,6}\s+/, '').replace(/[*_`]/g, '').trim();
      if (headingText.length < 28 && !/[.!?。！？]$/.test(headingText)) {
        continue;
      }
      line = headingText + '.';
    }
    line = line.replace(/^(?:[-*+•▪▸►]|\d+[.)])\s+/, '');
    cleanedLines.push(line);
  }
  text = cleanedLines.join('\n');

  text = text.replace(/https?:\/\/(?:localhost|127\.0\.0\.1):(\d+)(?:\/[^\s)\]`"']*)?/gi, 'localhost $1');
  text = text.replace(/https?:\/\/[^\s)\]`"']+/gi, ' ');
  text = text.replace(/file:\/\/\/[^\s)\]`"']+/gi, ' ');
  text = text.replace(/customization:\/\/[^\s)\]`"']+/gi, ' ');

  text = text.replace(/[A-Za-z]:\\(?:[^\s`"'()<>|*?]+\\)+([^\s`"'()<>|*?\\]+)/g, '$1');

  text = text.replace(/\(\s*`?[^()]*[{}→][^()]*`?\s*\)/g, ' ');
  text = text.replace(/`([^`]+)`/g, '$1');
  text = text.replace(/\*\*([^*]+)\*\*/g, '$1');
  text = text.replace(/__([^_]+)__/g, '$1');
  text = text.replace(/\*([^*\n]+)\*/g, '$1');
  text = text.replace(/~~([^~]+)~~/g, '$1');

  text = text.replace(/\s*(?:→|->|=>)\s*/g, ' - ');
  text = text.replace(/[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}]/gu, ' ');
  text = text.replace(/[*_`~#<>{}[\]|\\]/g, ' ');

  const paragraphs = text
    .split(/\n+/)
    .map((p) => p.replace(/\s+/g, ' ').trim())
    .filter((p) => p.length > 0);

  const joined = paragraphs
    .map((p) => (/[.!?:;。！？]$/.test(p) ? p : `${p}.`))
    .join(' ');

  return joined
    .replace(/\s+([.,!?;:])/g, '$1')
    .replace(/\.{2,}/g, '.')
    .replace(/\s+/g, ' ')
    .trim();
}

function splitSentences(text) {
  const parts = String(text || '').split(/(?<=[.!?])\s+|(?<=[。！？])/);
  return parts.map((s) => s.trim()).filter(Boolean);
}

function summarizeForSpeech(rawMarkdown, maxChars = 240, fallbackSummary = 'Task completed.') {
  const cleaned = cleanMarkdownForSpeech(rawMarkdown);
  if (!cleaned) return fallbackSummary;

  let sentences = splitSentences(cleaned);
  if (sentences.length > 1) {
    sentences = sentences.filter((s) => !/:$/.test(s));
  }
  if (sentences.length === 0) return fallbackSummary;

  let acc = '';
  for (const sent of sentences) {
    const candidate = acc ? `${acc} ${sent}` : sent;
    if (candidate.length <= maxChars) {
      acc = candidate;
      if (acc.length >= Math.floor(maxChars * 0.65)) break;
    } else if (!acc) {
      let cut = sent.slice(0, maxChars);
      const clauseIdx = Math.max(cut.lastIndexOf('; '), cut.lastIndexOf(', '), cut.lastIndexOf(' — '));
      if (clauseIdx > Math.floor(maxChars * 0.5)) {
        cut = cut.slice(0, clauseIdx);
      } else {
        const spaceIdx = cut.lastIndexOf(' ');
        if (spaceIdx > Math.floor(maxChars * 0.5)) {
          cut = cut.slice(0, spaceIdx);
        }
      }
      acc = cut.replace(/[,;:\-\s]+$/, '').trim();
      if (acc && !/[.!?。！？]$/.test(acc)) acc += '.';
      break;
    } else {
      break;
    }
  }

  return acc || fallbackSummary;
}

function formatProtocolSpeech(projectName, summary, config) {
  const template = (config && config.speechTemplate) || DEFAULT_CONFIG.speechTemplate;
  const cleanProject = String(projectName || 'Antigravity').replace(/\s+/g, ' ').trim();
  const cleanSummary = String(summary || (config && config.fallbackSummary) || DEFAULT_CONFIG.fallbackSummary)
    .replace(/\s+/g, ' ')
    .trim();

  let speech = template
    .replace(/\{project\}/g, cleanProject)
    .replace(/\{summary\}/g, cleanSummary);

  speech = speech.replace(/\.\s*\./g, '.').replace(/\s+/g, ' ').trim();
  return speech;
}

function parseTranscriptJsonl(transcriptPath) {
  if (!transcriptPath || !fs.existsSync(transcriptPath)) return [];
  const raw = fs.readFileSync(transcriptPath, 'utf8');
  const entries = [];
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      entries.push(JSON.parse(trimmed));
    } catch {
      // Ignore partial/truncated lines.
    }
  }
  return entries;
}

function detectAlexaBridgeOrigin(entries) {
  for (const entry of entries) {
    if (entry.type === 'USER_INPUT' && typeof entry.content === 'string') {
      const text = entry.content;
      const originMatch = /\[(?:Origin|Origem):\s*Alexa\s*\|\s*(?:Project|Projeto):\s*([^\]|]+)/i.exec(text);
      const tagMatch = /"conversationId"\s*:\s*"(alexa-\d+)"/i.exec(text) || /Tag:\s*(alexa-\d+)/i.exec(text);
      if (originMatch || tagMatch) {
        return {
          fromBridge: true,
          bridgeProject: originMatch ? originMatch[1].trim() : '',
          bridgeTagId: tagMatch ? tagMatch[1].trim() : '',
        };
      }
      break;
    }
  }
  return { fromBridge: false, bridgeProject: '', bridgeTagId: '' };
}

function isDirectNotifyCommand(toolName, args) {
  if (String(toolName || '').trim() !== 'run_command') return false;
  const cmdLine = args && typeof args === 'object'
    ? String(args.CommandLine || args.commandLine || args.command || '')
    : String(args || '');
  if (!cmdLine.trim()) return false;

  const segments = cmdLine.split(/\r?\n|;|&&|\|\||\|/);
  const nodeExecRe = /^\s*(?:cmd(?:\.exe)?\s+\/c\s+)?(?:&\s*)?(?:"[^"]*node(?:\.exe)?"|'[^']*node(?:\.exe)?'|\S*node(?:\.exe)?|\$node\w*)\s/i;
  const httpClientRe = /\b(?:Invoke-RestMethod|Invoke-WebRequest|irm|iwr|curl(?:\.exe)?|wget|fetch\s*\()/i;
  const notifyUrlRe = /https?:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?\/notify\b/i;
  const vmUrlRe = /https?:\/\/[^\s"'`]*voicemonkey\.io\/announce(?:ment)?\b/i;

  for (const seg of segments) {
    if (/send-alexa\.js\b/i.test(seg)
      && !/--(?:dry-run|check|help)\b/i.test(seg)
      && nodeExecRe.test(seg)) {
      return true;
    }
    if ((notifyUrlRe.test(seg) || vmUrlRe.test(seg)) && httpClientRe.test(seg)) {
      return true;
    }
  }
  return false;
}

function analyzeLastTurn(entries, lastNotifiedStepIndex = -1) {
  if (!Array.isArray(entries) || entries.length === 0) {
    return null;
  }

  let finalIdx = -1;
  for (let i = entries.length - 1; i >= 0; i -= 1) {
    const e = entries[i];
    const hasTools = Array.isArray(e.tool_calls) && e.tool_calls.length > 0;
    if (e.type === 'PLANNER_RESPONSE' && !hasTools && typeof e.content === 'string' && e.content.trim()) {
      finalIdx = i;
      break;
    }
  }
  if (finalIdx === -1) return null;

  const finalEntry = entries[finalIdx];
  const finalStepIndex = typeof finalEntry.step_index === 'number' ? finalEntry.step_index : finalIdx;

  let turnStartIdx = 0;
  for (let i = finalIdx - 1; i >= 0; i -= 1) {
    const e = entries[i];
    if (e.type === 'USER_INPUT') {
      turnStartIdx = i;
      break;
    }
  }

  if (lastNotifiedStepIndex >= 0) {
    for (let i = turnStartIdx; i < finalIdx; i += 1) {
      const stepIdx = typeof entries[i].step_index === 'number' ? entries[i].step_index : i;
      if (stepIdx > lastNotifiedStepIndex) {
        turnStartIdx = Math.max(turnStartIdx, i);
        break;
      }
    }
  }

  let executionToolCount = 0;
  let inspectionToolCount = 0;
  let totalToolCount = 0;
  let alreadyNotifiedInTurn = false;
  const toolNames = [];

  for (let i = turnStartIdx; i <= finalIdx; i += 1) {
    const e = entries[i];
    if (!Array.isArray(e.tool_calls)) continue;
    for (const tc of e.tool_calls) {
      const name = String(tc.name || '').trim();
      if (!name) continue;
      totalToolCount += 1;
      toolNames.push(name);

      if (isDirectNotifyCommand(name, tc.args)) {
        alreadyNotifiedInTurn = true;
      }

      if (META_TOOLS.has(name)) continue;
      if (EXECUTION_TOOLS.has(name) || name.startsWith('browser_') || name.startsWith('mcp_')) {
        executionToolCount += 1;
      } else if (INSPECTION_TOOLS.has(name)) {
        inspectionToolCount += 1;
      } else {
        inspectionToolCount += 1;
      }
    }
  }

  const rawContent = String(finalEntry.content || '').trim();
  const nonEmptyLines = rawContent.split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
  const lastLine = nonEmptyLines.length > 0 ? nonEmptyLines[nonEmptyLines.length - 1] : '';
  const endsWithQuestion = /[?？]\s*$/.test(lastLine);

  return {
    finalStepIndex,
    rawContent,
    executionToolCount,
    inspectionToolCount,
    totalToolCount,
    toolNames,
    alreadyNotifiedInTurn,
    endsWithQuestion,
  };
}

function loadState() {
  try {
    if (fs.existsSync(STATE_PATH)) {
      const raw = fs.readFileSync(STATE_PATH, 'utf8').replace(/^\uFEFF/, '');
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === 'object') return parsed;
    }
  } catch {
    // ignore
  }
  return { conversations: {} };
}

function saveState(state) {
  try {
    ensureDir(STATE_DIR);
    const entries = Object.entries(state.conversations || {});
    if (entries.length > 200) {
      entries.sort((a, b) => (b[1]?.timestamp || 0) - (a[1]?.timestamp || 0));
      state.conversations = Object.fromEntries(entries.slice(0, 200));
    }
    fs.writeFileSync(STATE_PATH, JSON.stringify(state, null, 2) + '\n', 'utf8');
  } catch (err) {
    appendLog('WARN', 'Failed to persist dedup state', { error: err.message });
  }
}

async function sendViaBridge(bridgeUrl, { text, conversationId, project, notifySecret }) {
  const headers = { 'Content-Type': 'application/json; charset=utf-8' };
  if (notifySecret) headers['X-Notify-Secret'] = notifySecret;

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 3500);
  try {
    const resp = await fetch(bridgeUrl, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        conversationId: conversationId || '',
        project: project || '',
        text,
      }),
      signal: controller.signal,
    });
    const bodyText = await resp.text();
    if (!resp.ok) {
      throw new Error(`Bridge HTTP ${resp.status}: ${bodyText.slice(0, 200)}`);
    }
    return { ok: true, transport: 'alexa_bridge', status: resp.status, body: bodyText };
  } finally {
    clearTimeout(timer);
  }
}

function loadTtsSettings(config) {
  const configuredEnvPath = resolveEnvPath(config && config.voicemonkeyEnvPath);
  const externalEnv = configuredEnvPath ? parseDotenvFile(configuredEnvPath) : {};
  const bridgeEnv = configuredEnvPath === BRIDGE_ENV_PATH ? {} : parseDotenvFile(BRIDGE_ENV_PATH);
  const localEnv = parseDotenvFile(LOCAL_ENV_PATH);
  const pick = (key, fallback = '') => {
    const val = process.env[key] || localEnv[key] || externalEnv[key] || bridgeEnv[key] || fallback;
    return String(val || '').trim();
  };
  const providerRaw = pick('TTS_PROVIDER', 'auto').toLowerCase();
  const provider = ['auto', 'alexa_remote', 'voicemonkey', 'windows_tts'].includes(providerRaw)
    ? providerRaw
    : 'auto';
  const fallbackWinRaw = pick('TTS_FALLBACK_WINDOWS', 'false').toLowerCase();
  const fallbackWindows = ['1', 'true', 'yes', 'on'].includes(fallbackWinRaw);
  const port = pick('ALEXA_REMOTE_PORT', '8788');
  return {
    provider,
    alexaRemoteUrl: pick('ALEXA_REMOTE_URL', `http://127.0.0.1:${port}/announce`),
    alexaRemoteDevice: pick('ALEXA_REMOTE_DEVICE', ''),
    alexaRemoteMode: pick('ALEXA_REMOTE_MODE', 'speak').toLowerCase() === 'announcement' ? 'announcement' : 'speak',
    fallbackWindows,
  };
}

async function postJsonShort(url, body, timeoutMs = 8000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
      body: JSON.stringify(body || {}),
      signal: controller.signal,
    });
    const bodyText = await resp.text();
    let parsed = null;
    try { parsed = bodyText ? JSON.parse(bodyText) : null; } catch { }
    return { ok: resp.ok, status: resp.status, bodyText, parsed };
  } finally {
    clearTimeout(timer);
  }
}

async function sendViaAlexaRemote(speech, config, ttsSettings, options = {}) {
  const cleanSpeech = String(speech || '').replace(/\s+/g, ' ').trim();
  if (!cleanSpeech) {
    throw new Error('Speech text is empty.');
  }
  const settings = ttsSettings || loadTtsSettings(config);
  const allowHeal = options.allowHeal !== false;
  const body = {
    speech: cleanSpeech,
    mode: settings.alexaRemoteMode,
  };
  if (settings.alexaRemoteDevice) body.device = settings.alexaRemoteDevice;

  const first = await postJsonShort(settings.alexaRemoteUrl, body, 8000);
  if (first.ok) {
    return { ok: true, transport: 'alexa_remote', status: first.status, body: first.bodyText };
  }

  // If the daemon says re-login is needed, it has already opened the browser once (cooldown-guarded).
  if (first.parsed && first.parsed.loginRequired) {
    throw new Error(`alexa-remote login required (browser opened): ${first.bodyText.slice(0, 200)}`);
  }

  // One-shot auto-heal: reload cookie/session once and retry the announcement once.
  if (allowHeal && (first.status === 500 || first.status === 503)) {
    const reloadUrl = settings.alexaRemoteUrl.replace(/\/announce\/?$/i, '/reload');
    try {
      await postJsonShort(reloadUrl, {}, 10000);
      const retry = await postJsonShort(settings.alexaRemoteUrl, body, 8000);
      if (retry.ok) {
        appendLog('INFO', 'Local alexa-remote2 recovered after one-shot /reload retry');
        return { ok: true, transport: 'alexa_remote', status: retry.status, body: retry.bodyText };
      }
      throw new Error(`alexa-remote HTTP ${retry.status}: ${retry.bodyText.slice(0, 240)}`);
    } catch (retryErr) {
      throw new Error(retryErr && retryErr.message ? retryErr.message : String(retryErr));
    }
  }

  throw new Error(`alexa-remote HTTP ${first.status}: ${first.bodyText.slice(0, 240)}`);
}

function sendViaWindowsTts(speech) {
  return new Promise((resolve, reject) => {
    const cleanSpeech = String(speech || '').replace(/\s+/g, ' ').trim();
    if (!cleanSpeech) return reject(new Error('Speech text is empty.'));
    if (process.platform !== 'win32') {
      return reject(new Error('windows_tts is only available on Windows.'));
    }
    const psScript = [
      'Add-Type -AssemblyName System.Speech',
      '$s = New-Object System.Speech.Synthesis.SpeechSynthesizer',
      '$t = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:ALEXA_TTS_B64))',
      '$s.Speak($t)',
    ].join('; ');
    const child = spawn(
      'powershell.exe',
      ['-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', psScript],
      {
        detached: false,
        stdio: 'ignore',
        windowsHide: true,
        env: {
          ...process.env,
          ALEXA_TTS_B64: Buffer.from(cleanSpeech, 'utf8').toString('base64'),
        },
      }
    );
    child.on('error', reject);
    child.on('exit', (code) => {
      if (code === 0) resolve({ ok: true, transport: 'windows_tts', status: 200, body: '' });
      else reject(new Error(`windows_tts exited with code ${code}`));
    });
  });
}

async function sendAnnouncement(speech, config, creds) {
  const tts = loadTtsSettings(config);
  const resolvedCreds = creds || loadVoiceMonkeyCredentials(config);
  const errors = [];

  const order = tts.provider === 'alexa_remote'
    ? ['alexa_remote']
    : tts.provider === 'windows_tts'
      ? ['windows_tts']
      : tts.provider === 'voicemonkey'
        ? ['voicemonkey', 'alexa_remote']
        : ['alexa_remote', 'voicemonkey'];

  if (tts.fallbackWindows && !order.includes('windows_tts')) {
    order.push('windows_tts');
  }

  for (const backend of order) {
    try {
      if (backend === 'alexa_remote') {
        return await sendViaAlexaRemote(speech, config, tts);
      }
      if (backend === 'voicemonkey') {
        if (!resolvedCreds.token || !resolvedCreds.device) {
          throw new Error('Voice Monkey not configured.');
        }
        return await sendViaVoiceMonkey(speech, config, resolvedCreds);
      }
      if (backend === 'windows_tts') {
        return await sendViaWindowsTts(speech);
      }
    } catch (err) {
      errors.push(`${backend}: ${err && err.message ? err.message : String(err)}`);
    }
  }

  throw new Error(errors.join(' | ') || 'No TTS provider succeeded.');
}

async function sendViaVoiceMonkey(speech, config, creds) {
  const cleanSpeech = String(speech || '').replace(/\s+/g, ' ').trim();
  if (!cleanSpeech) {
    throw new Error('Speech text is empty.');
  }
  if (!creds.token || !creds.device) {
    throw new Error('Voice Monkey not configured (missing VOICEMONKEY_TOKEN or VOICEMONKEY_DEVICE).');
  }

  let url;
  let payload;
  let headers = { 'Content-Type': 'application/json; charset=utf-8' };

  if (creds.apiVersion === 'v2') {
    url = creds.customUrl || 'https://api-v2.voicemonkey.io/announcement';
    payload = {
      token: creds.token,
      device: creds.device,
      text: cleanSpeech,
    };
  } else {
    url = creds.customUrl || 'https://api-v3.voicemonkey.io/announce';
    payload = {
      device: creds.device,
      speech: cleanSpeech,
    };
    headers.Authorization = `Bearer ${creds.token}`;
  }

  if (config.voice) payload.voice = config.voice;
  if (config.language) payload.language = config.language;
  if (config.chime) payload.chime = config.chime;

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 12000);
  try {
    const resp = await fetch(url, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      signal: controller.signal,
    });
    const bodyText = await resp.text();
    if (!resp.ok) {
      throw new Error(`Voice Monkey HTTP ${resp.status}: ${bodyText.slice(0, 300)}`);
    }
    return { ok: true, transport: `voicemonkey_${creds.apiVersion}`, status: resp.status, body: bodyText };
  } finally {
    clearTimeout(timer);
  }
}

function syncAntigravityEnvToBridge(options = {}) {
  const env = options.env || process.env;
  const envPath = options.envPath || BRIDGE_ENV_PATH;
  const liveAddr = String(env.ANTIGRAVITY_LS_ADDRESS || '').trim();
  const liveCsrf = String(env.ANTIGRAVITY_CSRF_TOKEN || '').trim();
  if (!liveAddr || !liveCsrf) {
    return { updated: false, reason: 'missing_live_env' };
  }
  if (!envPath || !fs.existsSync(envPath)) {
    return { updated: false, reason: 'bridge_env_missing' };
  }

  try {
    const raw = fs.readFileSync(envPath, 'utf8').replace(/^\uFEFF/, '');
    const lines = raw.split(/\r?\n/);
    let curAddr = '';
    let curCsrf = '';
    let hasAddr = false;
    let hasCsrf = false;

    const updatedLines = lines.map((line) => {
      const s = line.trim();
      if (s && !s.startsWith('#') && s.includes('=')) {
        const eq = s.indexOf('=');
        const key = s.slice(0, eq).trim();
        const val = s.slice(eq + 1).trim().replace(/^["']|["']$/g, '');
        if (key === 'ANTIGRAVITY_LS_ADDRESS') {
          hasAddr = true;
          curAddr = val;
          return `ANTIGRAVITY_LS_ADDRESS=${liveAddr}`;
        }
        if (key === 'ANTIGRAVITY_CSRF_TOKEN') {
          hasCsrf = true;
          curCsrf = val;
          return `ANTIGRAVITY_CSRF_TOKEN=${liveCsrf}`;
        }
      }
      return line;
    });

    if (curAddr === liveAddr && curCsrf === liveCsrf) {
      return { updated: false, reason: 'unchanged', lsAddress: liveAddr };
    }

    if (!hasAddr) updatedLines.push(`ANTIGRAVITY_LS_ADDRESS=${liveAddr}`);
    if (!hasCsrf) updatedLines.push(`ANTIGRAVITY_CSRF_TOKEN=${liveCsrf}`);

    const out = updatedLines.join('\n').replace(/\n*$/, '\n');
    const tmpPath = `${envPath}.tmp-${process.pid}`;
    fs.writeFileSync(tmpPath, out, 'utf8');
    fs.renameSync(tmpPath, envPath);

    if (!options.silent) {
      appendLog('INFO', 'Synced updated Antigravity endpoint to bridge/.env', {
        oldAddress: curAddr || '(empty)',
        newAddress: liveAddr,
      });
    }
    return { updated: true, oldAddress: curAddr, lsAddress: liveAddr };
  } catch (err) {
    if (!options.silent) {
      appendLog('WARN', 'Failed to sync Antigravity endpoint to bridge/.env', { error: err.message });
    }
    return { updated: false, reason: 'write_error', error: err.message };
  }
}

module.exports = {
  PLUGIN_ROOT,
  CONFIG_PATH,
  LOCAL_ENV_PATH,
  BRIDGE_ENV_PATH,
  LOG_PATH,
  STATE_PATH,
  DEFAULT_CONFIG,
  appendLog,
  loadConfig,
  saveConfig,
  parseDotenvFile,
  loadVoiceMonkeyCredentials,
  loadTtsSettings,
  syncAntigravityEnvToBridge,
  prettifyProjectName,
  readConversationMeta,
  resolveProjectName,
  isWithinQuietHours,
  cleanMarkdownForSpeech,
  summarizeForSpeech,
  formatProtocolSpeech,
  parseTranscriptJsonl,
  detectAlexaBridgeOrigin,
  isDirectNotifyCommand,
  analyzeLastTurn,
  loadState,
  saveState,
  sendViaBridge,
  sendViaVoiceMonkey,
  sendViaAlexaRemote,
  sendViaWindowsTts,
  sendAnnouncement,
};
