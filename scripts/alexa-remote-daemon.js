#!/usr/bin/env node
'use strict';

/**
 * Local Unlimited Alexa TTS Daemon (powered by optional alexa-remote2).
 *
 * Lives in the plugin repo with ZERO bundled npm dependencies. Runtime packages
 * and the user's Amazon session cookie live outside the repo under:
 *   %USERPROFILE%\.alexa-agent-bridge\local-tts\
 * (override with ALEXA_REMOTE_HOME).
 *
 * Modes:
 *   node alexa-remote-daemon.js --login   # One-time browser sign-in proxy on 127.0.0.1:3456
 *   node alexa-remote-daemon.js --serve   # Headless local HTTP TTS server on 127.0.0.1:8788
 */

const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const {
  appendLog,
  loadConfig,
  parseDotenvFile,
  BRIDGE_ENV_PATH,
  LOCAL_ENV_PATH,
} = require('./alexa-lib');

function getRuntimeEnv() {
  const bridgeEnv = parseDotenvFile(BRIDGE_ENV_PATH);
  const localEnv = parseDotenvFile(LOCAL_ENV_PATH);
  const pick = (key, fallback = '') => String(
    process.env[key] || localEnv[key] || bridgeEnv[key] || fallback
  ).trim();
  const locale = pick('BRIDGE_LOCALE', 'pt-BR');
  const defaultPage = locale.toLowerCase().startsWith('pt')
    ? 'amazon.com.br'
    : locale.toLowerCase().startsWith('de')
      ? 'amazon.de'
      : locale.toLowerCase().startsWith('fr-ca')
        ? 'amazon.ca'
        : locale.toLowerCase().startsWith('fr')
          ? 'amazon.fr'
          : locale.toLowerCase().startsWith('es-es')
            ? 'amazon.es'
            : locale.toLowerCase().startsWith('es-mx')
              ? 'amazon.com.mx'
              : locale.toLowerCase().startsWith('it')
                ? 'amazon.it'
                : locale.toLowerCase().startsWith('ja')
                  ? 'amazon.co.jp'
                  : locale.toLowerCase().startsWith('en-gb')
                    ? 'amazon.co.uk'
                    : locale.toLowerCase().startsWith('hi')
                      ? 'amazon.in'
                      : 'amazon.com';

  return {
    homeDir: pick('ALEXA_REMOTE_HOME', path.join(os.homedir(), '.alexa-agent-bridge', 'local-tts')),
    port: Number(pick('ALEXA_REMOTE_PORT', '8788')) || 8788,
    proxyPort: Number(pick('ALEXA_REMOTE_PROXY_PORT', '3456')) || 3456,
    amazonPage: pick('ALEXA_AMAZON_PAGE', defaultPage),
    acceptLanguage: pick('ALEXA_ACCEPT_LANGUAGE', locale),
    serviceHost: pick('ALEXA_SERVICE_HOST', ''),
    defaultDevice: pick('ALEXA_REMOTE_DEVICE', pick('VOICEMONKEY_DEVICE', '')),
    defaultMode: pick('ALEXA_REMOTE_MODE', 'speak').toLowerCase() === 'announcement' ? 'announcement' : 'speak',
  };
}

function loadAlexaRemoteClass(homeDir) {
  const pkgPath = path.join(homeDir, 'node_modules', 'alexa-remote2');
  if (!fs.existsSync(pkgPath)) {
    throw new Error(
      `alexa-remote2 is not installed in "${homeDir}". Run bridge\\scripts\\LoginAlexaLocal.bat or: npm install --prefix "${homeDir}" alexa-remote2`
    );
  }
  const mod = require(pkgPath);
  return mod.default || mod.AlexaRemote || mod;
}

function cookieFilePath(homeDir) {
  return path.join(homeDir, 'alexa-cookie.json');
}

function loadSavedCookie(filePath) {
  if (!fs.existsSync(filePath)) return null;
  try {
    const raw = fs.readFileSync(filePath, 'utf8').replace(/^\uFEFF/, '');
    const parsed = JSON.parse(raw);
    if (parsed && (parsed.localCookie || parsed.refreshToken || typeof parsed === 'string')) {
      return parsed;
    }
  } catch (err) {
    appendLog('WARN', 'Failed to parse alexa-cookie.json', { error: err.message });
  }
  return null;
}

function saveCookieAtomic(filePath, data) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const tmp = `${filePath}.tmp-${process.pid}`;
  fs.writeFileSync(tmp, JSON.stringify(data, null, 2) + '\n', 'utf8');
  fs.renameSync(tmp, filePath);
}

function summarizeDevices(alexa) {
  const out = [];
  const seen = new Set();
  for (const [serial, dev] of Object.entries(alexa.serialNumbers || {})) {
    if (!dev || seen.has(serial)) continue;
    seen.add(serial);
    out.push({
      serial,
      name: String(dev.accountName || ''),
      family: String(dev.deviceFamily || ''),
      online: Boolean(dev.online),
      isMultiroom: Boolean(dev.isMultiroomDevice),
      canSpeak: Array.isArray(dev.capabilities)
        ? dev.capabilities.includes('VOLUME_SETTING') || dev.capabilities.includes('AUDIO_PLAYER')
        : Boolean(dev.isControllable),
    });
  }
  return out;
}

function pickDevice(alexa, requestedNameOrSerial) {
  const devices = summarizeDevices(alexa);
  if (devices.length === 0) return null;

  const target = String(requestedNameOrSerial || '').trim();
  if (target) {
    const lower = target.toLowerCase();
    const exact = devices.find((d) => d.serial === target || d.name.toLowerCase() === lower);
    if (exact) return exact;
    const partial = devices.find((d) => d.name.toLowerCase().includes(lower));
    if (partial) return partial;
  }

  const score = (d) => {
    let s = 0;
    if (d.online) s += 100;
    if (!d.isMultiroom) s += 20;
    if (d.canSpeak) s += 15;
    if (/^(ECHO|KNIGHT|ROOK|BISON|EAGLE|SPEAKER)/i.test(d.family)) s += 10;
    if (/echo/i.test(d.name)) s += 5;
    return s;
  };
  devices.sort((a, b) => score(b) - score(a));
  return devices[0];
}

function openBrowser(url) {
  try {
    if (process.platform === 'win32') {
      const child = spawn('cmd.exe', ['/c', 'start', '', url], {
        detached: true,
        stdio: 'ignore',
        windowsHide: true,
      });
      child.unref();
    }
  } catch {
    // Non-fatal; user can open the URL manually.
  }
}

function baseInitOptions(cfg, overrides = {}) {
  const proxyLang = cfg.acceptLanguage.replace('-', '_');
  const opts = {
    amazonPage: cfg.amazonPage,
    baseAmazonPage: cfg.amazonPage,
    amazonPageProxyLanguage: proxyLang,
    acceptLanguage: cfg.acceptLanguage,
    bluetooth: false,
    notifications: false,
    usePushConnection: false,
    cookieRefreshInterval: 4 * 24 * 60 * 60 * 1000,
    deviceAppName: 'Alexa Agent Bridge',
    ...overrides,
  };
  if (cfg.serviceHost) opts.alexaServiceHost = cfg.serviceHost;
  return opts;
}

async function runLoginMode(cfg) {
  const AlexaRemote = loadAlexaRemoteClass(cfg.homeDir);
  const cPath = cookieFilePath(cfg.homeDir);
  const alexa = new AlexaRemote();

  const proxyUrl = `http://127.0.0.1:${cfg.proxyPort}`;
  console.log('=== Alexa Agent Bridge — Local Unlimited TTS Login ===');
  console.log(`Amazon region : ${cfg.amazonPage} (${cfg.acceptLanguage})`);
  console.log(`Cookie path   : ${cPath}`);
  console.log(`Opening browser at ${proxyUrl} — sign in to your Amazon account once.`);

  let saved = false;
  alexa.on('cookie', () => {
    const data = alexa.cookieData || (alexa.cookie ? { localCookie: alexa.cookie, csrf: alexa.csrf } : null);
    if (data) {
      saveCookieAtomic(cPath, data);
      saved = true;
      console.log(`[OK] Session cookie saved to ${cPath}`);
    }
  });

  setTimeout(() => openBrowser(proxyUrl), 1200);

  await new Promise((resolve, reject) => {
    alexa.init(
      baseInitOptions(cfg, {
        proxyOnly: true,
        proxyOwnIp: '127.0.0.1',
        proxyPort: cfg.proxyPort,
        proxyLogLevel: 'warn',
        logger: (msg) => {
          const text = String(msg || '');
          if (/open|http|proxy|cookie|error|success/i.test(text)) {
            console.log(text);
          }
        },
      }),
      (err) => {
        if (err) return reject(err);
        if (!saved && (alexa.cookieData || alexa.cookie)) {
          saveCookieAtomic(cPath, alexa.cookieData || { localCookie: alexa.cookie, csrf: alexa.csrf });
          saved = true;
        }
        resolve();
      }
    );
  });

  const devices = summarizeDevices(alexa);
  console.log(`[OK] Connected! Discovered ${devices.length} device(s):`);
  for (const d of devices) {
    console.log(`  - ${d.name || '(unnamed)'} [family=${d.family}, online=${d.online}, serial=${d.serial}]`);
  }
  const picked = pickDevice(alexa, cfg.defaultDevice);
  if (picked) {
    console.log(`[INFO] Default speaker selected: ${picked.name} (${picked.serial})`);
  }
  try { alexa.stopProxyServer(); } catch { }
  try { alexa.stop(); } catch { }
}

function isLoginRequiredError(errMsg) {
  const s = String(errMsg || '').toLowerCase();
  return (
    s.includes('cookie_missing')
    || s.includes('login')
    || s.includes('no access token')
    || s.includes('re-auth')
    || s.includes('unauth')
    || s.includes('401')
    || s.includes('registration data')
  );
}

function createDaemon(cfg) {
  const cPath = cookieFilePath(cfg.homeDir);
  const LOGIN_OPEN_COOLDOWN_MS = 30 * 60 * 1000;
  const state = {
    alexa: null,
    ready: false,
    initializing: false,
    loginRequired: false,
    loginProxyActive: false,
    lastLoginOpenAt: 0,
    lastError: '',
    lastRefreshAt: null,
    selectedDevice: null,
  };
  const loginUrl = `http://127.0.0.1:${cfg.proxyPort}`;

  function attachCookieListener(alexa) {
    alexa.on('cookie', () => {
      try {
        const data = alexa.cookieData || (alexa.cookie ? { localCookie: alexa.cookie, csrf: alexa.csrf } : null);
        if (data && (data.localCookie || data.refreshToken)) {
          saveCookieAtomic(cPath, data);
          state.lastRefreshAt = new Date().toISOString();
          state.loginRequired = false;
        }
      } catch (err) {
        appendLog('WARN', 'Failed to persist refreshed alexa cookie', { error: err.message });
      }
    });
  }

  function startBrowserLoginFlow(shouldOpenBrowser = true) {
    const now = Date.now();
    if (state.loginProxyActive) {
      if (shouldOpenBrowser && now - state.lastLoginOpenAt > LOGIN_OPEN_COOLDOWN_MS) {
        state.lastLoginOpenAt = now;
        openBrowser(loginUrl);
      }
      return { started: false, alreadyActive: true, loginUrl };
    }
    if (now - state.lastLoginOpenAt < LOGIN_OPEN_COOLDOWN_MS && shouldOpenBrowser) {
      return { started: false, cooldown: true, loginUrl };
    }

    let AlexaRemote;
    try {
      AlexaRemote = loadAlexaRemoteClass(cfg.homeDir);
    } catch (err) {
      state.lastError = err.message;
      return { started: false, error: err.message, loginUrl };
    }

    state.loginProxyActive = true;
    state.lastLoginOpenAt = now;
    const loginAlexa = new AlexaRemote();
    attachCookieListener(loginAlexa);

    appendLog('INFO', 'Starting one-time Amazon login proxy for user re-authentication', { loginUrl });
    if (shouldOpenBrowser) {
      setTimeout(() => openBrowser(loginUrl), 1000);
    }

    loginAlexa.init(
      baseInitOptions(cfg, {
        proxyOnly: true,
        proxyOwnIp: '127.0.0.1',
        proxyPort: cfg.proxyPort,
        proxyLogLevel: 'warn',
        logger: () => { },
      }),
      (err) => {
        state.loginProxyActive = false;
        try { loginAlexa.stopProxyServer(); } catch { }
        if (err) {
          state.lastError = err.message || String(err);
          state.loginRequired = true;
          appendLog('WARN', 'Amazon browser login flow ended with error', { error: state.lastError });
          try { loginAlexa.stop(); } catch { }
          return;
        }
        try {
          const data = loginAlexa.cookieData || (loginAlexa.cookie ? { localCookie: loginAlexa.cookie, csrf: loginAlexa.csrf } : null);
          if (data) saveCookieAtomic(cPath, data);
        } catch { }
        if (state.alexa) {
          try { state.alexa.stop(); } catch { }
        }
        state.alexa = loginAlexa;
        state.ready = true;
        state.loginRequired = false;
        state.lastError = '';
        state.lastLoginOpenAt = 0;
        state.lastRefreshAt = new Date().toISOString();
        state.selectedDevice = pickDevice(loginAlexa, cfg.defaultDevice);
        appendLog('INFO', 'Browser login completed; local alexa-remote2 daemon ready', {
          device: state.selectedDevice ? state.selectedDevice.name : '(none)',
        });
      }
    );

    return { started: true, alreadyActive: false, loginUrl };
  }

  async function initAlexa() {
    if (state.initializing) return;
    const saved = loadSavedCookie(cPath);
    if (!saved) {
      state.ready = false;
      state.loginRequired = true;
      state.lastError = 'cookie_missing';
      return;
    }

    state.initializing = true;
    try {
      const AlexaRemote = loadAlexaRemoteClass(cfg.homeDir);
      if (state.alexa) {
        try { state.alexa.stop(); } catch { }
      }
      const alexa = new AlexaRemote();
      attachCookieListener(alexa);

      await new Promise((resolve, reject) => {
        alexa.init(
          baseInitOptions(cfg, {
            cookie: saved,
            logger: () => { },
          }),
          (err) => (err ? reject(err) : resolve())
        );
      });

      state.alexa = alexa;
      state.ready = true;
      state.loginRequired = false;
      state.lastError = '';
      state.lastLoginOpenAt = 0;
      state.lastRefreshAt = new Date().toISOString();
      state.selectedDevice = pickDevice(alexa, cfg.defaultDevice);
      appendLog('INFO', 'Local alexa-remote2 daemon ready', {
        device: state.selectedDevice ? state.selectedDevice.name : '(none)',
        devices: summarizeDevices(alexa).length,
      });
    } catch (err) {
      state.ready = false;
      state.lastError = err && err.message ? err.message : String(err);
      state.loginRequired = isLoginRequiredError(state.lastError);
      appendLog('ERROR', 'Local alexa-remote2 init failed', {
        error: state.lastError,
        loginRequired: state.loginRequired,
      });
    } finally {
      state.initializing = false;
    }
  }

  function readJsonBody(req) {
    return new Promise((resolve, reject) => {
      const chunks = [];
      let total = 0;
      req.on('data', (c) => {
        total += c.length;
        if (total > 256 * 1024) {
          reject(new Error('Body too large'));
          req.destroy();
          return;
        }
        chunks.push(c);
      });
      req.on('end', () => {
        try {
          const text = Buffer.concat(chunks).toString('utf8');
          resolve(text.trim() ? JSON.parse(text) : {});
        } catch (err) {
          reject(err);
        }
      });
      req.on('error', reject);
    });
  }

  function sendJson(res, status, obj) {
    const body = JSON.stringify(obj);
    res.writeHead(status, {
      'Content-Type': 'application/json; charset=utf-8',
      'Content-Length': Buffer.byteLength(body),
    });
    res.end(body);
  }

  function sendSequence(alexa, serial, mode, speech) {
    return new Promise((resolve, reject) => {
      const cmd = mode === 'announcement' ? 'announcement' : 'speak';
      alexa.sendSequenceCommand(serial, cmd, speech, (err, body) => {
        if (err) return reject(err);
        resolve(body);
      });
    });
  }

  const server = http.createServer(async (req, res) => {
    const urlPath = (req.url || '/').split('?')[0];

    if (req.method === 'GET' && urlPath === '/health') {
      const devices = state.alexa ? summarizeDevices(state.alexa) : [];
      return sendJson(res, 200, {
        ok: true,
        provider: 'alexa_remote',
        ready: state.ready,
        initializing: state.initializing,
        cookieExists: fs.existsSync(cPath),
        loginRequired: state.loginRequired,
        loginProxyActive: state.loginProxyActive,
        loginUrl,
        selectedDevice: state.selectedDevice,
        deviceCount: devices.length,
        lastRefreshAt: state.lastRefreshAt,
        lastError: state.lastError,
      });
    }

    if (req.method === 'GET' && urlPath === '/devices') {
      const devices = state.alexa ? summarizeDevices(state.alexa) : [];
      return sendJson(res, 200, { ok: state.ready, devices });
    }

    if (req.method === 'POST' && urlPath === '/login/open') {
      let openIt = true;
      try {
        const body = await readJsonBody(req);
        if (body && body.openBrowser === false) openIt = false;
      } catch {
        // Default to opening browser.
      }
      const result = startBrowserLoginFlow(openIt);
      return sendJson(res, 200, { ok: true, ...result });
    }

    if (req.method === 'POST' && urlPath === '/reload') {
      await initAlexa();
      return sendJson(res, state.ready ? 200 : 503, {
        ok: state.ready,
        loginRequired: state.loginRequired,
        loginUrl,
        lastError: state.lastError,
        selectedDevice: state.selectedDevice,
      });
    }

    if (req.method === 'POST' && urlPath === '/announce') {
      try {
        const body = await readJsonBody(req);
        const speech = String(body.speech || body.text || '').replace(/\s+/g, ' ').trim();
        if (!speech) return sendJson(res, 400, { ok: false, error: 'speech is required' });

        if (!state.ready || !state.alexa) {
          await initAlexa();
        }
        if (!state.ready || !state.alexa) {
          const needsLogin = state.loginRequired || !fs.existsSync(cPath);
          if (needsLogin) {
            startBrowserLoginFlow(true);
          }
          return sendJson(res, 503, {
            ok: false,
            error: state.lastError || 'alexa_remote_not_ready',
            loginRequired: needsLogin,
            loginUrl,
          });
        }

        const requested = String(body.device || cfg.defaultDevice || '').trim();
        const target = pickDevice(state.alexa, requested);
        if (!target) {
          return sendJson(res, 503, { ok: false, error: 'no_echo_devices_found' });
        }

        const sharedCfg = loadConfig();
        const mode = String(body.mode || sharedCfg.alexaRemoteMode || cfg.defaultMode || 'speak').toLowerCase() === 'announcement'
          ? 'announcement'
          : 'speak';

        await sendSequence(state.alexa, target.serial, mode, speech);
        appendLog('INFO', 'Sent announcement via local alexa-remote2', {
          device: target.name,
          mode,
          chars: speech.length,
        });
        return sendJson(res, 200, {
          ok: true,
          transport: 'alexa_remote',
          device: target.name,
          mode,
          chars: speech.length,
        });
      } catch (err) {
        const detail = err && err.message ? err.message : String(err);
        const needsLogin = isLoginRequiredError(detail);
        if (needsLogin) {
          state.ready = false;
          state.loginRequired = true;
          startBrowserLoginFlow(true);
        }
        appendLog('ERROR', 'Local alexa-remote2 announce failed', { error: detail, loginRequired: needsLogin });
        return sendJson(res, needsLogin ? 503 : 500, {
          ok: false,
          error: detail,
          loginRequired: needsLogin,
          loginUrl,
        });
      }
    }

    return sendJson(res, 404, { ok: false, error: 'not_found' });
  });

  server.listen(cfg.port, '127.0.0.1', () => {
    appendLog('INFO', 'Local alexa-remote2 daemon listening', {
      url: `http://127.0.0.1:${cfg.port}`,
      cookieExists: fs.existsSync(cPath),
    });
    void initAlexa();
  });
}

async function main() {
  const cfg = getRuntimeEnv();
  if (process.argv.includes('--login')) {
    await runLoginMode(cfg);
    return;
  }
  createDaemon(cfg);
}

main().catch((err) => {
  console.error(JSON.stringify({ ok: false, error: err && err.message ? err.message : String(err) }));
  appendLog('ERROR', 'alexa-remote-daemon fatal error', { error: err && err.message ? err.message : String(err) });
  process.exitCode = 1;
});
