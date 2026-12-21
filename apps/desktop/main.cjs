'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const net = require('node:net');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');

const APP_NAME = 'OpenMusicStudio';
const APP_VERSION = '1.0.0';
const API_HOST = '127.0.0.1';
const DEFAULT_ACESTEP_URL = 'http://127.0.0.1:8001';
const HEALTH_TIMEOUT_MS = 30_000;
const HEALTH_POLL_MS = 250;
// Per-request budget for one GET /api/health. In acestep mode the API's health handler probes
// ACE-Step (httpx, 3 s timeout) before answering; on Windows a refused loopback connect alone
// takes ~2 s, so a healthy sidecar routinely answers in 2-3 s. This must exceed that probe.
const HEALTH_REQUEST_TIMEOUT_MS = 5_000;
// Exact inline module body injected by @vitejs/plugin-react (getPreambleCode('/') / base '/').
// Kept in sync with plugin-react 6.x so development CSP can allow it by hash, not 'unsafe-inline'.
const VITE_REACT_REFRESH_PREAMBLE = [
  'import { injectIntoGlobalHook } from "/@react-refresh";',
  'injectIntoGlobalHook(window);',
  'window.$RefreshReg$ = () => {};',
  'window.$RefreshSig$ = () => (type) => type;',
].join('\n');
const VITE_REACT_REFRESH_PREAMBLE_CSP_HASH = `'sha256-${crypto
  .createHash('sha256')
  .update(VITE_REACT_REFRESH_PREAMBLE, 'utf8')
  .digest('base64')}'`;

const guardedSessions = new WeakSet();
const guardedContents = new WeakSet();
const sessionOrigins = new WeakMap();
const sessionContentSecurityPolicies = new WeakMap();

function buildContentSecurityPolicy({ development = false } = {}) {
  const scriptSrc = development
    ? `script-src 'self' ${VITE_REACT_REFRESH_PREAMBLE_CSP_HASH}`
    : "script-src 'self'";
  return [
    "default-src 'self'",
    "base-uri 'self'",
    "connect-src 'self'",
    "font-src 'self' data:",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "img-src 'self' data: blob:",
    "media-src 'self' blob:",
    "object-src 'none'",
    scriptSrc,
    "style-src 'self' 'unsafe-inline'",
    "worker-src 'self' blob:",
  ].join('; ');
}

function defaultDataDirectory(platform = process.platform, env = process.env, home = os.homedir()) {
  if (env.OPENMUSIC_DATA_DIR) return path.resolve(env.OPENMUSIC_DATA_DIR);
  if (platform === 'win32') {
    return path.join(env.APPDATA || path.join(home, 'AppData', 'Roaming'), APP_NAME);
  }
  if (platform === 'darwin') {
    return path.join(home, 'Library', 'Application Support', APP_NAME);
  }
  return path.join(env.XDG_DATA_HOME || path.join(home, '.local', 'share'), APP_NAME);
}

function isLoopbackHost(hostname) {
  const host = hostname.toLowerCase().replace(/^\[|\]$/g, '');
  if (host === 'localhost' || host === '::1') return true;
  if (net.isIPv4(host)) return Number(host.split('.')[0]) === 127;
  return false;
}

function normalizeLocalAcestepUrl(value = DEFAULT_ACESTEP_URL) {
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    throw new Error('ACESTEP_API_URL must be an HTTP URL on this device.');
  }
  if (
    parsed.protocol !== 'http:' ||
    !isLoopbackHost(parsed.hostname) ||
    parsed.username ||
    parsed.password ||
    (parsed.pathname !== '' && parsed.pathname !== '/') ||
    parsed.search ||
    parsed.hash
  ) {
    throw new Error('ACESTEP_API_URL must point to a local HTTP service, such as http://127.0.0.1:8001.');
  }
  return `${parsed.protocol}//${parsed.host}`;
}

function normalizeLocalHttpOrigin(value, name) {
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    throw new Error(`${name} must be a local HTTP URL.`);
  }
  if (
    parsed.protocol !== 'http:' ||
    !isLoopbackHost(parsed.hostname) ||
    parsed.username ||
    parsed.password ||
    (parsed.pathname !== '' && parsed.pathname !== '/') ||
    parsed.search ||
    parsed.hash
  ) {
    throw new Error(`${name} must point to a local HTTP service, such as http://127.0.0.1:8000.`);
  }
  return parsed.origin;
}

function resolveDevelopmentUrls(isPackaged, env = process.env) {
  if (isPackaged) return undefined;
  const devValue = env.OPENMUSIC_DEV_URL;
  const webValue = env.OPENMUSIC_WEB_URL;
  const apiValue = env.OPENMUSIC_API_URL;
  if (!devValue && !webValue && !apiValue) return undefined;

  // Always target one local FastAPI origin that serves the UI (no separate Node/Vite proxy).
  if (devValue) {
    const origin = normalizeLocalHttpOrigin(devValue, 'OPENMUSIC_DEV_URL');
    return { origin, webOrigin: origin, apiOrigin: origin };
  }

  if (webValue && apiValue) {
    const webOrigin = normalizeLocalHttpOrigin(webValue, 'OPENMUSIC_WEB_URL');
    const apiOrigin = normalizeLocalHttpOrigin(apiValue, 'OPENMUSIC_API_URL');
    if (webOrigin !== apiOrigin) {
      throw new Error(
        'Development URLs must share one local FastAPI origin; do not use a separate Node proxy.',
      );
    }
    return { origin: apiOrigin, webOrigin: apiOrigin, apiOrigin };
  }

  const name = apiValue ? 'OPENMUSIC_API_URL' : 'OPENMUSIC_WEB_URL';
  const origin = normalizeLocalHttpOrigin(apiValue || webValue, name);
  return { origin, webOrigin: origin, apiOrigin: origin };
}

function resolveAppIconPath(platform = process.platform, desktopDirectory = __dirname) {
  const file = platform === 'win32' ? 'app.ico' : platform === 'darwin' ? 'app.icns' : 'app.png';
  return path.join(desktopDirectory, 'assets', file);
}

function buildSidecarEnvironment(parentEnv = process.env, dataDirectory = defaultDataDirectory()) {
  const env = { ...parentEnv };
  env.OPENMUSIC_DATA_DIR = path.resolve(parentEnv.OPENMUSIC_DATA_DIR || dataDirectory);
  env.OPENMUSIC_MUSIC_BACKEND = parentEnv.OPENMUSIC_MUSIC_BACKEND || 'acestep';
  env.ACESTEP_API_URL = normalizeLocalAcestepUrl(parentEnv.ACESTEP_API_URL || DEFAULT_ACESTEP_URL);
  return env;
}

function buildSidecarArgs(port) {
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new RangeError('The sidecar port must be an integer from 1 to 65535.');
  }
  return ['--host', API_HOST, '--port', String(port)];
}

function resolveSidecarPath({ packaged, resourcesPath, desktopDirectory = __dirname, platform = process.platform }) {
  const executable = `openmusic-api${platform === 'win32' ? '.exe' : ''}`;
  if (packaged) return path.join(resourcesPath, 'api', executable);
  return path.resolve(desktopDirectory, '..', '..', 'dist-api', executable);
}

function isAllowedLocalUrl(candidate, localOrigin) {
  try {
    const parsed = new URL(candidate);
    const expected = new URL(localOrigin);
    if (parsed.origin === expected.origin) return true;
    const websocketMatch =
      (expected.protocol === 'http:' && parsed.protocol === 'ws:') ||
      (expected.protocol === 'https:' && parsed.protocol === 'wss:');
    return websocketMatch && parsed.hostname === expected.hostname && parsed.port === expected.port;
  } catch {
    return false;
  }
}

function splashHtml(status = 'Starting the local music engine…') {
  const escaped = String(status).replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[char]);
  return `<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:;">
<title>OpenMusic Studio</title>
<style>
  :root{color-scheme:dark;font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;background:#0b0e12;color:#e8edf2}
  *{box-sizing:border-box}body{min-height:100vh;margin:0;display:grid;place-items:center;background:radial-gradient(ellipse at 50% 42%,#1a2530 0,#10151a 38%,#0b0e12 76%)}
  main{width:min(410px,calc(100vw - 48px));text-align:center}.mark{width:64px;height:64px;margin:0 auto 22px;border:1px solid #334554;border-radius:20px;background:#111921;display:grid;place-items:center;box-shadow:0 14px 44px #0008;color:#72d8dc;font-size:31px}
  h1{font-size:22px;letter-spacing:.01em;margin:0 0 3px;font-weight:650}.version{color:#82909e;font-size:12px;letter-spacing:.12em;text-transform:uppercase}.state{margin:35px 0 0;color:#a8b3bf}.track{height:3px;margin:13px auto 0;max-width:230px;background:#1d2730;border-radius:9px;overflow:hidden}.track i{display:block;width:35%;height:100%;background:linear-gradient(90deg,#58bccb,#8f80e8);border-radius:9px;animation:loading 1.4s ease-in-out infinite}@keyframes loading{0%{transform:translateX(-110%)}100%{transform:translateX(320%)}}
</style></head><body><main><div class="mark" aria-hidden="true">♫</div><h1>OpenMusic Studio</h1><div class="version">Version ${APP_VERSION}</div><p class="state">${escaped}</p><div class="track" aria-hidden="true"><i></i></div></main></body></html>`;
}

function listen(server, port = 0, host = API_HOST) {
  return new Promise((resolve, reject) => {
    const onError = (error) => {
      server.removeListener('listening', onListening);
      reject(error);
    };
    const onListening = () => {
      server.removeListener('error', onError);
      const address = server.address();
      resolve(address.port);
    };
    server.once('error', onError);
    server.once('listening', onListening);
    server.listen(port, host);
  });
}

function closeServer(server) {
  return new Promise((resolve) => {
    if (!server || !server.listening) return resolve();
    server.close(() => resolve());
    server.closeAllConnections?.();
  });
}

async function findFreePort(host = API_HOST) {
  const server = net.createServer();
  const port = await listen(server, 0, host);
  await closeServer(server);
  return port;
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function waitForHealth({
  url,
  timeoutMs = HEALTH_TIMEOUT_MS,
  intervalMs = HEALTH_POLL_MS,
  requestTimeoutMs = HEALTH_REQUEST_TIMEOUT_MS,
  fetchImpl = globalThis.fetch,
  shouldAbort = () => false,
}) {
  const deadline = Date.now() + timeoutMs;
  let lastError = 'No response from the local API.';
  while (Date.now() < deadline) {
    if (shouldAbort()) throw new Error('The local API process exited before becoming healthy.');
    let requestBudget = requestTimeoutMs;
    try {
      const remaining = Math.max(1, deadline - Date.now());
      requestBudget = Math.min(requestTimeoutMs, remaining);
      const response = await fetchImpl(url, { signal: AbortSignal.timeout(requestBudget) });
      if (shouldAbort()) throw new Error('The local API process exited before becoming healthy.');
      if (response.ok) {
        const health = await response.json();
        if (health?.status === 'ok') return health;
        lastError = 'The local API returned an unexpected health response.';
      } else {
        lastError = `The local API returned HTTP ${response.status}.`;
      }
    } catch (error) {
      if (error instanceof Error && error.message === 'The local API process exited before becoming healthy.') throw error;
      if (error instanceof Error && error.name === 'TimeoutError') {
        lastError = `A health request did not answer within ${requestBudget} ms.`;
      } else {
        lastError = error instanceof Error ? error.message : String(error);
      }
    }
    await delay(Math.min(intervalMs, Math.max(0, deadline - Date.now())));
  }
  throw new Error(`The local API did not become healthy within ${Math.ceil(timeoutMs / 1000)} seconds. ${lastError}`);
}

async function startSidecar({
  executablePath,
  port,
  dataDirectory,
  parentEnv = process.env,
  spawnImpl = spawn,
  platform = process.platform,
  timeoutMs = HEALTH_TIMEOUT_MS,
  intervalMs = HEALTH_POLL_MS,
  requestTimeoutMs = HEALTH_REQUEST_TIMEOUT_MS,
  fetchImpl = globalThis.fetch,
  onSpawn = () => {},
}) {
  const child = spawnImpl(executablePath, buildSidecarArgs(port), {
    cwd: path.dirname(executablePath),
    env: buildSidecarEnvironment(parentEnv, dataDirectory),
    windowsHide: true,
    detached: platform !== 'win32',
    stdio: 'ignore',
  });
  let spawnError;
  let exited = false;
  child.once('error', (error) => { spawnError = error; });
  child.once('exit', () => { exited = true; });
  try {
    onSpawn(child);
    const health = await waitForHealth({
      url: `http://${API_HOST}:${port}/api/health`,
      timeoutMs,
      intervalMs,
      requestTimeoutMs,
      fetchImpl,
      shouldAbort: () => Boolean(spawnError || exited),
    });
    return { child, health };
  } catch (error) {
    await terminateSidecarTree(child, { platform, spawnImpl });
    throw error;
  }
}

function waitForChildExit(child, timeoutMs) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return Promise.resolve(true);
  return new Promise((resolve) => {
    let finished = false;
    const done = (exited) => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      child.removeListener('exit', onExit);
      child.removeListener('close', onExit);
      resolve(exited);
    };
    const onExit = () => done(true);
    const timer = setTimeout(() => done(false), timeoutMs);
    child.once('exit', onExit);
    child.once('close', onExit);
  });
}

function runTaskkill(pid, spawnImpl, timeoutMs) {
  return new Promise((resolve) => {
    let killer;
    let finished = false;
    const finish = (success) => {
      if (finished) return;
      finished = true;
      clearTimeout(timer);
      resolve(success);
    };
    const timer = setTimeout(() => {
      try { killer?.kill(); } catch { /* Best effort. */ }
      finish(false);
    }, timeoutMs);
    try {
      killer = spawnImpl('taskkill.exe', ['/PID', String(pid), '/T', '/F'], {
        windowsHide: true,
        stdio: 'ignore',
      });
      killer.once('error', () => finish(false));
      killer.once('close', (code) => finish(code === 0));
    } catch {
      finish(false);
    }
  });
}

async function terminateSidecarTree(child, {
  platform = process.platform,
  spawnImpl = spawn,
  processKill = process.kill.bind(process),
  timeoutMs = 2_000,
} = {}) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return;
  if (platform === 'win32' && child.pid) {
    const killedTree = await runTaskkill(child.pid, spawnImpl, Math.min(timeoutMs, 3_000));
    if (!killedTree && child.exitCode === null && child.signalCode === null) {
      try { child.kill(); } catch { /* The process may already have exited. */ }
    }
  } else if (child.pid) {
    try {
      processKill(-child.pid, 'SIGTERM');
    } catch {
      try { child.kill('SIGTERM'); } catch { /* The process may already have exited. */ }
    }
  } else {
    try { child.kill(); } catch { /* The process may already have exited. */ }
  }

  if (await waitForChildExit(child, timeoutMs)) return;
  if (platform === 'win32') {
    try { child.kill('SIGKILL'); } catch { /* Best effort after taskkill. */ }
  } else if (child.pid) {
    try {
      processKill(-child.pid, 'SIGKILL');
    } catch {
      try { child.kill('SIGKILL'); } catch { /* Best effort. */ }
    }
  }
  await waitForChildExit(child, timeoutMs);
}

function makeLogger(logPath) {
  return (message) => {
    const line = `[${new Date().toISOString()}] ${message}\n`;
    try { fs.appendFileSync(logPath, line, 'utf8'); } catch { /* Logging must not stop startup. */ }
  };
}

function createAboutHandler(electron, windowRef) {
  return () => {
    const options = {
      type: 'info',
      title: 'About OpenMusic Studio',
      message: 'OpenMusic Studio',
      detail: `Version ${APP_VERSION}\nLocal-first music workstation`,
      buttons: ['Close'],
    };
    if (windowRef && !windowRef.isDestroyed()) void electron.dialog.showMessageBox(windowRef, options);
    else void electron.dialog.showMessageBox(options);
  };
}

function installApplicationMenu(electron, windowRef) {
  const about = createAboutHandler(electron, windowRef);
  const template = [
    {
      label: 'File',
      submenu: [{ label: 'Quit', accelerator: process.platform === 'darwin' ? 'Command+Q' : 'Alt+F4', role: 'quit' }],
    },
    { label: 'Help', submenu: [{ label: 'About OpenMusic Studio', click: about }] },
  ];
  if (process.platform === 'darwin') {
    template.unshift({ label: 'OpenMusic Studio', submenu: [{ label: 'About OpenMusic Studio', click: about }, { type: 'separator' }, { role: 'quit' }] });
  }
  electron.Menu.setApplicationMenu(electron.Menu.buildFromTemplate(template));
}

function configureRendererSecurity(window, localOrigin, { development = false } = {}) {
  const contents = window.webContents;
  const session = contents.session;
  sessionOrigins.set(session, localOrigin);
  if (!sessionContentSecurityPolicies.has(session)) {
    sessionContentSecurityPolicies.set(session, buildContentSecurityPolicy({ development }));
  }
  if (!guardedContents.has(contents)) {
    contents.setWindowOpenHandler(({ url }) => {
      try {
        const parsed = new URL(url);
        if (isAllowedLocalUrl(url, sessionOrigins.get(session)) && parsed.pathname.startsWith('/api/licenses/')) {
          return { action: 'allow', overrideBrowserWindowOptions: {
            width: 800, height: 640, show: true, backgroundColor: '#0b0e12',
            icon: resolveAppIconPath(),
            webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true, webSecurity: true, webviewTag: false },
          } };
        }
      } catch { /* Invalid URL. */ }
      return { action: 'deny' };
    });
    contents.on('did-create-window', (child) => {
      configureRendererSecurity(child, sessionOrigins.get(session), { development });
    });
    contents.on('will-navigate', (event, destination) => {
      if (!isAllowedLocalUrl(destination, sessionOrigins.get(session))) event.preventDefault();
    });
    contents.on('will-redirect', (event, destination) => {
      if (!isAllowedLocalUrl(destination, sessionOrigins.get(session))) event.preventDefault();
    });
    contents.on('will-attach-webview', (event) => event.preventDefault());
    guardedContents.add(contents);
  }
  if (!guardedSessions.has(session)) {
    session.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    session.setPermissionCheckHandler(() => false);
    session.webRequest.onBeforeRequest({ urls: ['http://*/*', 'https://*/*', 'ws://*/*', 'wss://*/*'] }, (details, callback) => {
      callback({ cancel: !isAllowedLocalUrl(details.url, sessionOrigins.get(session)) });
    });
    session.webRequest.onHeadersReceived((details, callback) => {
      if (!isAllowedLocalUrl(details.url, sessionOrigins.get(session))) return callback({ responseHeaders: details.responseHeaders });
      const csp = sessionContentSecurityPolicies.get(session) || buildContentSecurityPolicy();
      callback({ responseHeaders: { ...details.responseHeaders, 'Content-Security-Policy': [csp], 'X-Content-Type-Options': ['nosniff'], 'Referrer-Policy': ['no-referrer'] } });
    });
    guardedSessions.add(session);
  }
}

function makeWindow(electron, splash = false) {
  const iconPath = resolveAppIconPath();
  return new electron.BrowserWindow({
    width: splash ? 480 : 1440, height: splash ? 320 : 920,
    minWidth: splash ? 480 : 980, minHeight: splash ? 320 : 640,
    resizable: !splash, frame: !splash, show: false,
    backgroundColor: '#0b0e12', title: `OpenMusic Studio ${APP_VERSION}`, icon: iconPath,
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true,
      webSecurity: true, allowRunningInsecureContent: false, webviewTag: false },
  });
}

async function createSplashWindow(electron) {
  const splash = makeWindow(electron, true);
  await splash.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(splashHtml())}`);
  splash.show();
  return splash;
}

function acquireSingleInstance(app, currentWindow) {
  if (!app.requestSingleInstanceLock()) {
    app.quit();
    return false;
  }
  app.on('second-instance', () => {
    const target = currentWindow();
    if (target && !target.isDestroyed()) {
      if (target.isMinimized()) target.restore();
      target.show();
      target.focus();
    }
  });
  return true;
}

async function runElectronApp(electron = require('electron')) {
  const { app, dialog } = electron;
  app.setName('OpenMusic Studio');
  const dataDirectory = defaultDataDirectory(process.platform, process.env);
  app.setPath('userData', dataDirectory);
  let window;
  let splash;
  if (!acquireSingleInstance(app, () => (window && !window.isDestroyed() ? window : splash))) return;
  await app.whenReady();
  if (process.platform === 'darwin' && app.dock?.setIcon) {
    try { app.dock.setIcon(resolveAppIconPath('darwin')); } catch { /* Custom dock icon is best-effort. */ }
  }
  await fs.promises.mkdir(path.join(dataDirectory, 'logs'), { recursive: true });

  const logsDirectory = path.join(dataDirectory, 'logs');
  const logPath = path.join(logsDirectory, 'desktop.log');
  const portPath = path.join(logsDirectory, 'port.txt');
  const log = makeLogger(logPath);
  splash = await createSplashWindow(electron);
  let sidecar;
  let quitting = false;
  let shutdownPromise;

  const closeAttemptResources = async () => {
    if (sidecar) {
      const child = sidecar;
      sidecar = undefined;
      await terminateSidecarTree(child);
    }
  };

  const beginShutdown = async () => {
    if (shutdownPromise) return shutdownPromise;
    quitting = true;
    shutdownPromise = (async () => {
      await closeAttemptResources();
      log('OpenMusic Studio stopped.');
      app.quit();
    })();
    return shutdownPromise;
  };

  const openMainWindow = async (appOrigin, { development = false } = {}) => {
    window = makeWindow(electron);
    configureRendererSecurity(window, appOrigin, { development });
    await window.loadURL(appOrigin);
    installApplicationMenu(electron, window);
    window.show();
    if (splash && !splash.isDestroyed()) splash.close();
    splash = undefined;
  };

  const launchAttempt = async () => {
    const developmentUrls = resolveDevelopmentUrls(app.isPackaged, process.env);
    if (developmentUrls) {
      const appOrigin = developmentUrls.origin;
      const apiPort = Number(new URL(appOrigin).port || 80);
      log(`Using development FastAPI origin ${appOrigin}; no sidecar will be spawned.`);
      await fs.promises.writeFile(portPath, `${apiPort}\n`, 'utf8');
      await waitForHealth({ url: `${appOrigin}/api/health` });
      await openMainWindow(appOrigin, { development: true });
      return;
    }
    const apiPort = await findFreePort();
    const executablePath = resolveSidecarPath({
      packaged: app.isPackaged,
      resourcesPath: process.resourcesPath,
    });
    if (!fs.existsSync(executablePath)) {
      throw new Error('The local API executable was not found in the application resources.');
    }
    log(`Starting local API on ${API_HOST}:${apiPort}.`);
    await fs.promises.writeFile(portPath, `${apiPort}\n`, 'utf8');
    try {
      const launched = await startSidecar({
        executablePath,
        port: apiPort,
        dataDirectory,
        parentEnv: process.env,
        onSpawn: (child) => {
          sidecar = child;
          sidecar.once('exit', (code, signal) => {
            log(`Local API exited with code ${code ?? 'null'} and signal ${signal ?? 'none'}.`);
          });
        },
      });
      sidecar = launched.child;
    } catch (error) {
      sidecar = undefined;
      throw error;
    }
    log(`Local API health check passed at ${API_HOST}:${apiPort}.`);
    await openMainWindow(`http://${API_HOST}:${apiPort}`);
  };

  app.on('before-quit', (event) => {
    if (quitting) return;
    event.preventDefault();
    void beginShutdown();
  });
  app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') void beginShutdown();
  });
  process.once('exit', () => {
    if (sidecar && sidecar.exitCode === null && sidecar.signalCode === null) {
      try { sidecar.kill(); } catch { /* Last-resort direct-child cleanup. */ }
    }
  });

  while (true) {
    try {
      await launchAttempt();
      break;
    } catch (error) {
      if (quitting) return;
      const message = error instanceof Error ? error.message : String(error);
      log('Startup attempt failed; diagnostic details are shown in the startup dialog.');
      await closeAttemptResources();
      if (window && !window.isDestroyed()) window.destroy();
      window = undefined;
      const dialogOptions = {
        type: 'error',
        title: 'OpenMusic Studio could not start',
        message: 'The local music service did not start.',
        detail: `${message}\n\nLog file: ${logPath}`,
        buttons: ['Retry', 'Quit'],
        defaultId: 0,
        cancelId: 1,
        noLink: true,
      };
      const result = splash && !splash.isDestroyed()
        ? await dialog.showMessageBox(splash, dialogOptions)
        : await dialog.showMessageBox(dialogOptions);
      if (result.response !== 0) {
        await beginShutdown();
        return;
      }
    }
  }
}

if (require.main === module) {
  runElectronApp().catch((error) => {
    try { fs.appendFileSync(path.join(defaultDataDirectory(), 'logs', 'desktop.log'), `${new Date().toISOString()} Startup failed before the startup dialog could be shown.\n`); } catch { /* Best effort before the dialog. */ }
    try {
      const { app, dialog } = require('electron');
      void app.whenReady().then(() => dialog.showErrorBox('OpenMusic Studio failed', error.message));
    } catch {
      process.stderr.write('OpenMusic Studio failed before startup completed; a sanitized diagnostic was written to desktop.log.\n');
    }
    process.exitCode = 1;
  });
}

module.exports = {
  APP_VERSION,
  acquireSingleInstance,
  API_HOST,
  DEFAULT_ACESTEP_URL,
  buildContentSecurityPolicy,
  buildSidecarArgs,
  buildSidecarEnvironment,
  configureRendererSecurity,
  defaultDataDirectory,
  findFreePort,
  HEALTH_REQUEST_TIMEOUT_MS,
  isAllowedLocalUrl,
  normalizeLocalAcestepUrl,
  normalizeLocalHttpOrigin,
  resolveAppIconPath,
  resolveDevelopmentUrls,
  resolveSidecarPath,
  startSidecar,
  splashHtml,
  terminateSidecarTree,
  VITE_REACT_REFRESH_PREAMBLE,
  VITE_REACT_REFRESH_PREAMBLE_CSP_HASH,
  waitForHealth,
};
