'use strict';

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const { test } = require('node:test');
const {
  APP_VERSION,
  acquireSingleInstance,
  buildContentSecurityPolicy,
  buildSidecarArgs,
  buildSidecarEnvironment,
  configureRendererSecurity,
  defaultDataDirectory,
  findFreePort,
  HEALTH_REQUEST_TIMEOUT_MS,
  isAllowedLocalUrl,
  normalizeLocalAcestepUrl,
  resolveAppIconPath,
  resolveDevelopmentUrls,
  resolveSidecarPath,
  startSidecar,
  VITE_REACT_REFRESH_PREAMBLE,
  VITE_REACT_REFRESH_PREAMBLE_CSP_HASH,
  waitForHealth,
} = require('../main.cjs');

test('defaults to the platform data directory and app version', () => {
  const home = path.join('home', 'person');
  assert.equal(APP_VERSION, '1.0.0');
  assert.equal(defaultDataDirectory('win32', { APPDATA: 'C:\\Users\\Person\\AppData\\Roaming' }, home), path.join('C:\\Users\\Person\\AppData\\Roaming', 'OpenMusicStudio'));
  assert.equal(defaultDataDirectory('darwin', {}, home), path.join(home, 'Library', 'Application Support', 'OpenMusicStudio'));
  assert.equal(defaultDataDirectory('linux', { XDG_DATA_HOME: path.join(home, '.data') }, home), path.join(home, '.data', 'OpenMusicStudio'));
  assert.equal(defaultDataDirectory('linux', { OPENMUSIC_DATA_DIR: 'chosen-data' }, home), path.resolve('chosen-data'));
});

test('uses a dynamic loopback API port and the required sidecar arguments', async () => {
  const port = await findFreePort();
  assert.ok(Number.isInteger(port) && port > 0 && port <= 65535);
  assert.deepEqual(buildSidecarArgs(port), ['--host', '127.0.0.1', '--port', String(port)]);
  assert.throws(() => buildSidecarArgs(0), RangeError);
});

test('resolves development and packaged sidecar paths', () => {
  const devPath = resolveSidecarPath({ packaged: false, desktopDirectory: path.join('repo', 'apps', 'desktop'), platform: 'win32' });
  const packagedPath = resolveSidecarPath({ packaged: true, resourcesPath: path.join('bundle', 'resources'), platform: 'win32' });
  assert.ok(devPath.endsWith(path.join('dist-api', 'openmusic-api.exe')));
  assert.ok(packagedPath.endsWith(path.join('resources', 'api', 'openmusic-api.exe')));
});

test('sets local backend defaults and rejects a remote ACE-Step URL', () => {
  const environment = buildSidecarEnvironment({}, path.join('data', 'OpenMusicStudio'));
  assert.equal(environment.OPENMUSIC_MUSIC_BACKEND, 'acestep');
  assert.equal(environment.ACESTEP_API_URL, 'http://127.0.0.1:8001');
  assert.equal(environment.OPENMUSIC_DATA_DIR, path.resolve('data', 'OpenMusicStudio'));
  assert.equal(normalizeLocalAcestepUrl('http://localhost:8002/'), 'http://localhost:8002');
  assert.throws(() => buildSidecarEnvironment({ ACESTEP_API_URL: 'https://music.example.com' }, 'data'), /local HTTP service/);
  assert.throws(() => normalizeLocalAcestepUrl('http://127.0.0.1:8001/api'), /local HTTP service/);
});

test('supports a single loopback FastAPI development origin and ignores overrides when packaged', () => {
  assert.deepEqual(resolveDevelopmentUrls(false, {
    OPENMUSIC_DEV_URL: 'http://127.0.0.1:8000',
  }), {
    origin: 'http://127.0.0.1:8000',
    webOrigin: 'http://127.0.0.1:8000',
    apiOrigin: 'http://127.0.0.1:8000',
  });
  assert.deepEqual(resolveDevelopmentUrls(false, {
    OPENMUSIC_WEB_URL: 'http://127.0.0.1:8000',
    OPENMUSIC_API_URL: 'http://127.0.0.1:8000',
  }), {
    origin: 'http://127.0.0.1:8000',
    webOrigin: 'http://127.0.0.1:8000',
    apiOrigin: 'http://127.0.0.1:8000',
  });
  assert.deepEqual(resolveDevelopmentUrls(false, {
    OPENMUSIC_API_URL: 'http://127.0.0.1:9000',
  }), {
    origin: 'http://127.0.0.1:9000',
    webOrigin: 'http://127.0.0.1:9000',
    apiOrigin: 'http://127.0.0.1:9000',
  });
  assert.equal(resolveDevelopmentUrls(true, {
    OPENMUSIC_DEV_URL: 'http://127.0.0.1:8000',
  }), undefined);
  assert.throws(() => resolveDevelopmentUrls(false, {
    OPENMUSIC_WEB_URL: 'http://127.0.0.1:5173',
    OPENMUSIC_API_URL: 'http://127.0.0.1:8000',
  }), /same local FastAPI origin|Node proxy/);
  assert.throws(() => resolveDevelopmentUrls(false, {
    OPENMUSIC_WEB_URL: 'https://remote.example',
    OPENMUSIC_API_URL: 'https://remote.example',
  }), /local HTTP/);
});

test('allows only the app origin and its matching development websocket', () => {
  const origin = 'http://127.0.0.1:8000';
  assert.equal(isAllowedLocalUrl(`${origin}/api/health`, origin), true);
  assert.equal(isAllowedLocalUrl('ws://127.0.0.1:8000/', origin), true);
  assert.equal(isAllowedLocalUrl('http://localhost:8000/api/health', origin), false);
  assert.equal(isAllowedLocalUrl('http://127.0.0.1:5173/api/health', origin), false);
  assert.equal(isAllowedLocalUrl('https://example.com/', origin), false);
  assert.equal(isAllowedLocalUrl('file:///etc/passwd', origin), false);
});

test('health wait returns only for the local API health payload', async () => {
  const health = await waitForHealth({
    url: 'http://127.0.0.1:45678/api/health',
    timeoutMs: 200,
    fetchImpl: async () => new Response(JSON.stringify({ status: 'ok' }), { status: 200 }),
  });
  assert.equal(health.status, 'ok');
  await assert.rejects(waitForHealth({
    url: 'http://127.0.0.1:45678/api/health',
    timeoutMs: 12,
    intervalMs: 2,
    fetchImpl: async () => new Response('unavailable', { status: 503 }),
  }), /did not become healthy/);
});

test('startup failure kills the sidecar process tree before returning', async () => {
  const child = new EventEmitter();
  child.pid = 31415;
  child.exitCode = null;
  child.signalCode = null;
  child.kill = () => { child.exitCode = 1; process.nextTick(() => child.emit('exit', 1, 'SIGTERM')); };
  const calls = [];
  const spawnImpl = (command, args, options) => {
    calls.push({ command, args, options });
    if (command === 'taskkill.exe') {
      const killer = new EventEmitter();
      process.nextTick(() => {
        child.exitCode = 1;
        child.signalCode = 'SIGTERM';
        child.emit('exit', null, 'SIGTERM');
        killer.emit('close', 0, null);
      });
      return killer;
    }
    return child;
  };
  await assert.rejects(startSidecar({
    executablePath: 'C:\\app\\openmusic-api.exe',
    port: 45678,
    dataDirectory: 'C:\\data\\OpenMusicStudio',
    parentEnv: {},
    spawnImpl,
    platform: 'win32',
    timeoutMs: 12,
    intervalMs: 2,
    fetchImpl: async () => { throw new Error('connection refused'); },
  }), /did not become healthy/);
  assert.equal(child.exitCode, 1);
  assert.equal(calls[0].options.windowsHide, true);
  assert.deepEqual(calls[0].args, ['--host', '127.0.0.1', '--port', '45678']);
  assert.equal(calls[1].command, 'taskkill.exe');
  assert.deepEqual(calls[1].args, ['/PID', '31415', '/T', '/F']);
  assert.equal(calls[1].options.windowsHide, true);
});

// Regression: packaged startup on Windows. In acestep mode (the packaged default) the API's
// /api/health probes ACE-Step at 127.0.0.1:8001 before answering. With ACE-Step not running, a
// refused loopback connect on Windows takes ~2 s, so health answered in ~2-2.6 s while the desktop
// aborted every request after 1 s; startup timed out at 30 s and taskkill /F produced "exit code 1".
const SLOW_HEALTH_DELAY_MS = 2_200;

async function withSlowHealthServer(run) {
  const server = http.createServer((request, response) => {
    if (request.url !== '/api/health') {
      response.writeHead(404).end();
      return;
    }
    const timer = setTimeout(() => {
      response.writeHead(200, { 'content-type': 'application/json' });
      response.end(JSON.stringify({ status: 'ok', version: '1.0.0', backends: { music: 'acestep', music_available: false } }));
    }, SLOW_HEALTH_DELAY_MS);
    request.socket.once('close', () => clearTimeout(timer));
  });
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  try {
    return await run(server.address().port);
  } finally {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
}

function fakeSidecarSpawn() {
  const child = new EventEmitter();
  child.pid = 27182;
  child.exitCode = null;
  child.signalCode = null;
  child.kill = () => { child.exitCode = 1; process.nextTick(() => child.emit('exit', 1, null)); };
  const calls = [];
  const spawnImpl = (command, args, options) => {
    calls.push({ command, args, options });
    if (command === 'taskkill.exe') {
      const killer = new EventEmitter();
      process.nextTick(() => {
        child.exitCode = 1;
        child.emit('exit', 1, null);
        killer.emit('close', 0, null);
      });
      return killer;
    }
    return child;
  };
  return { child, calls, spawnImpl };
}

test('per-request health budget exceeds the API ACE-Step availability probe', () => {
  // apps/api/src/openmusic/backends/acestep.py is_available() uses httpx timeout=3.0 s.
  assert.equal(HEALTH_REQUEST_TIMEOUT_MS, 5_000);
  assert.ok(HEALTH_REQUEST_TIMEOUT_MS > 3_000, `HEALTH_REQUEST_TIMEOUT_MS=${HEALTH_REQUEST_TIMEOUT_MS}`);
  assert.ok(HEALTH_REQUEST_TIMEOUT_MS > SLOW_HEALTH_DELAY_MS);
});

test('startup accepts a real loopback sidecar whose /api/health answers slower than 1 second', async () => {
  await withSlowHealthServer(async (port) => {
    const { child, calls, spawnImpl } = fakeSidecarSpawn();
    const started = Date.now();
    const launched = await startSidecar({
      executablePath: 'C:\\app\\openmusic-api.exe',
      port,
      dataDirectory: 'C:\\data\\OpenMusicStudio',
      parentEnv: {},
      spawnImpl,
      platform: 'win32',
      timeoutMs: 10_000,
      intervalMs: 50,
      // Default per-request budget and real fetch: this is what the packaged app uses.
    });
    assert.equal(launched.child, child);
    assert.equal(launched.health.status, 'ok');
    assert.ok(Date.now() - started >= SLOW_HEALTH_DELAY_MS - 100);
    assert.equal(child.exitCode, null, 'a healthy sidecar must not be killed');
    assert.equal(calls.some((call) => call.command === 'taskkill.exe'), false);
    assert.equal(calls[0].options.env.OPENMUSIC_MUSIC_BACKEND, 'acestep');
  });
});

test('a per-request budget shorter than the health latency reproduces the startup timeout', async () => {
  await withSlowHealthServer(async (port) => {
    await assert.rejects(waitForHealth({
      url: `http://127.0.0.1:${port}/api/health`,
      timeoutMs: 2_500,
      intervalMs: 50,
      requestTimeoutMs: 1_000, // The previous hard-coded value.
    }), /did not become healthy within 3 seconds\. A health request did not answer within \d+ ms\./);
  });
});

test('ships non-default platform icon assets', async () => {
  const assets = path.join(__dirname, '..', 'assets');
  const png = await fs.promises.readFile(path.join(assets, 'app.png'));
  const ico = await fs.promises.readFile(path.join(assets, 'app.ico'));
  const icns = await fs.promises.readFile(path.join(assets, 'app.icns'));
  assert.deepEqual([...png.subarray(0, 8)], [137, 80, 78, 71, 13, 10, 26, 10]);
  assert.equal(ico.readUInt16LE(2), 1);
  assert.equal(icns.toString('ascii', 0, 4), 'icns');
  assert.ok(resolveAppIconPath('win32', path.join('repo', 'apps', 'desktop')).endsWith(path.join('assets', 'app.ico')));
  assert.ok(resolveAppIconPath('darwin', path.join('repo', 'apps', 'desktop')).endsWith(path.join('assets', 'app.icns')));
  assert.ok(resolveAppIconPath('linux', path.join('repo', 'apps', 'desktop')).endsWith(path.join('assets', 'app.png')));
});

test('single-instance lock quits the second process and focuses the first', () => {
  const refused = new EventEmitter();
  refused.requestSingleInstanceLock = () => false;
  let quit = false;
  refused.quit = () => { quit = true; };
  assert.equal(acquireSingleInstance(refused, () => undefined), false);
  assert.equal(quit, true);
  const primary = new EventEmitter();
  primary.requestSingleInstanceLock = () => true;
  let calls = [];
  const window = { isDestroyed: () => false, isMinimized: () => true,
    restore: () => calls.push('restore'), show: () => calls.push('show'), focus: () => calls.push('focus') };
  assert.equal(acquireSingleInstance(primary, () => window), true);
  primary.emit('second-instance');
  assert.deepEqual(calls, ['restore', 'show', 'focus']);
});

test('renderer blocks external requests and permits only local license popups', () => {
  const contents = new EventEmitter();
  let beforeRequest;
  let headersReceived;
  const session = { setPermissionRequestHandler: (fn) => { session.permission = fn; },
    setPermissionCheckHandler: (fn) => { session.permissionCheck = fn; }, webRequest: {
    onBeforeRequest: (_filter, handler) => { beforeRequest = handler; },
    onHeadersReceived: (handler) => { headersReceived = handler; },
  } };
  contents.session = session;
  contents.setWindowOpenHandler = (handler) => { contents.open = handler; };
  configureRendererSecurity({ webContents: contents }, 'http://127.0.0.1:8000');
  let result;
  session.permission(null, 'media', (value) => { result = value; });
  assert.equal(result, false);
  assert.equal(session.permissionCheck(), false);
  beforeRequest({ url: 'https://example.com/path' }, (value) => { result = value; });
  assert.equal(result.cancel, true);
  beforeRequest({ url: 'http://127.0.0.1:8000/api/health' }, (value) => { result = value; });
  assert.equal(result.cancel, false);
  assert.equal(contents.open({ url: 'https://example.com' }).action, 'deny');
  const popup = contents.open({ url: 'http://127.0.0.1:8000/api/licenses/ace-step-1.5' });
  assert.equal(popup.action, 'allow');
  assert.equal(popup.overrideBrowserWindowOptions.webPreferences.nodeIntegration, false);
  assert.equal(popup.overrideBrowserWindowOptions.webPreferences.sandbox, true);
  headersReceived({ url: 'http://127.0.0.1:8000/', responseHeaders: {} }, (value) => { result = value; });
  const csp = result.responseHeaders['Content-Security-Policy'][0];
  assert.match(csp, /connect-src 'self'/);
  assert.match(csp, /script-src 'self'/);
  assert.doesNotMatch(csp, /script-src[^;]*'unsafe-inline'/);
  assert.doesNotMatch(csp, /script-src[^;]*'sha256-/);
  assert.equal(csp, buildContentSecurityPolicy());
});

test('packaged CSP stays strict while development CSP allows only the Vite React preamble hash', () => {
  const packaged = buildContentSecurityPolicy();
  const development = buildContentSecurityPolicy({ development: true });
  assert.equal(
    VITE_REACT_REFRESH_PREAMBLE_CSP_HASH,
    "'sha256-Z2/iFzh9VMlVkEOar1f/oSHWwQk3ve1qk/C2WdsC4Xk='",
  );
  assert.match(
    VITE_REACT_REFRESH_PREAMBLE,
    /import \{ injectIntoGlobalHook \} from "\/@react-refresh";/,
  );
  assert.match(packaged, /script-src 'self'/);
  assert.doesNotMatch(packaged, /script-src[^;]*'unsafe-inline'/);
  assert.doesNotMatch(packaged, /script-src[^;]*'sha256-/);
  assert.equal(
    development.includes(`script-src 'self' ${VITE_REACT_REFRESH_PREAMBLE_CSP_HASH}`),
    true,
  );
  assert.doesNotMatch(development, /script-src[^;]*'unsafe-inline'/);
  assert.match(development, /connect-src 'self'/);
  assert.notEqual(packaged, development);
});

test('development renderer CSP allows the Vite React preamble hash without unsafe-inline', () => {
  const contents = new EventEmitter();
  let headersReceived;
  const session = {
    setPermissionRequestHandler() {},
    setPermissionCheckHandler() {},
    webRequest: {
      onBeforeRequest() {},
      onHeadersReceived: (handler) => { headersReceived = handler; },
    },
  };
  contents.session = session;
  contents.setWindowOpenHandler = () => {};
  configureRendererSecurity({ webContents: contents }, 'http://127.0.0.1:5173', { development: true });
  let result;
  headersReceived({ url: 'http://127.0.0.1:5173/', responseHeaders: {} }, (value) => { result = value; });
  const csp = result.responseHeaders['Content-Security-Policy'][0];
  assert.equal(csp, buildContentSecurityPolicy({ development: true }));
  assert.equal(csp.includes(VITE_REACT_REFRESH_PREAMBLE_CSP_HASH), true);
  assert.doesNotMatch(csp, /script-src[^;]*'unsafe-inline'/);
  assert.equal(isAllowedLocalUrl('ws://127.0.0.1:5173/', 'http://127.0.0.1:5173'), true);
});
