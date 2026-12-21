'use strict';

/**
 * Packaged mock-flow QA for the unpacked Electron app, plus portable CDP mode.
 *
 * Derived from apps/web/tests/smoke.spec.ts, plus ACE-Step unavailable → explicit
 * mock selection, version switch, export, and relaunch persistence against an
 * isolated data directory inside this worktree.
 *
 * Self-test (syntax/logic only — does not launch the packaged app):
 *   node scripts/smoke-packaged-flow.cjs --self-test
 *
 * Full smoke (only after coordinator build finishes; not run by this task):
 *   node scripts/smoke-packaged-flow.cjs
 *   node scripts/smoke-packaged-flow.cjs --exe "path\\to\\OpenMusic Studio.exe"
 *   node scripts/smoke-packaged-flow.cjs --portable
 *   node scripts/smoke-packaged-flow.cjs --portable --exe "path\\to\\OpenMusicStudio-*-portable.exe"
 *
 * Portable mode launches the NSIS portable wrapper as an owned child with
 * --remote-debugging-port=0, reads <OPENMUSIC_DATA_DIR>\\DevToolsActivePort, and
 * attaches via Playwright chromium.connectOverCDP on loopback only (Playwright
 * _electron.launch times out against the portable wrapper).
 *
 * Playwright resolution defaults to <repo>/apps/web. If that tree has no
 * node_modules (common in bare worktrees), set OPENMUSIC_WEB_ROOT to a project
 * apps/web that already has @playwright/test installed — do not install deps.
 *
 * Limitations: observes renderer Page requests only (not all Chromium/main-process
 * background traffic). Does not click external docs links. Does not download
 * weights, call cloud APIs, or touch real user data directories. Portable CDP
 * attach depends on DevToolsActivePort under OPENMUSIC_DATA_DIR.
 */

const fs = require('node:fs');
const path = require('node:path');
const { spawn } = require('node:child_process');

const WORKTREE_ROOT = path.resolve(__dirname, '..');
const DEFAULT_WEB_APP_ROOT = path.join(WORKTREE_ROOT, 'apps', 'web');
const DEFAULT_EXE = path.join(WORKTREE_ROOT, 'dist', 'win-unpacked', 'OpenMusic Studio.exe');
const DEFAULT_PORTABLE_EXE = path.join(WORKTREE_ROOT, 'dist', 'OpenMusicStudio-1.0.0-portable.exe');
const SANDBOX_PARENT = path.join(WORKTREE_ROOT, '.qa-sandbox');
const PROJECT_NAME = 'Packaged smoke project';
const SONG_PROMPT = 'warm indie pop with acoustic guitar';
const REMOTE_DEBUGGING_ARG = '--remote-debugging-port=0';

function parseArgs(argv) {
  const out = { selfTest: false, portable: false, exe: null };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === '--self-test') out.selfTest = true;
    else if (arg === '--portable') out.portable = true;
    else if (arg === '--exe') {
      out.exe = argv[i + 1];
      i += 1;
    } else if (arg.startsWith('--exe=')) out.exe = arg.slice('--exe='.length);
  }
  if (out.exe == null || out.exe === '') {
    out.exe = out.portable ? DEFAULT_PORTABLE_EXE : DEFAULT_EXE;
  }
  return out;
}

function playwrightResolveRoots() {
  const roots = [];
  const override = process.env.OPENMUSIC_WEB_ROOT;
  if (override && String(override).trim()) {
    roots.push(path.resolve(String(override).trim()));
  }
  roots.push(DEFAULT_WEB_APP_ROOT);
  return roots;
}

function evidence(label, detail) {
  const text = detail === undefined ? String(label) : `${label}: ${detail}`;
  console.error(`EVIDENCE: ${text}`);
  return text;
}

function fail(message, detail) {
  if (detail !== undefined) evidence('detail', typeof detail === 'string' ? detail : JSON.stringify(detail, null, 2));
  console.error(`FAIL: ${message}`);
  const error = new Error(message);
  error.failMessage = message;
  throw error;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function isLoopbackHost(hostname) {
  const host = String(hostname || '').toLowerCase().replace(/^\[|\]$/g, '');
  if (!host) return false;
  if (host === 'localhost' || host === '::1') return true;
  if (/^127(\.\d{1,3}){3}$/.test(host)) return true;
  return false;
}

function isAllowedRendererUrl(rawUrl) {
  let url;
  try {
    url = new URL(rawUrl);
  } catch {
    return false;
  }
  if (['data:', 'blob:', 'file:', 'about:', 'devtools:', 'chrome:', 'chrome-extension:'].includes(url.protocol)) {
    return true;
  }
  if (url.protocol === 'http:' || url.protocol === 'https:' || url.protocol === 'ws:' || url.protocol === 'wss:') {
    return isLoopbackHost(url.hostname);
  }
  return false;
}

function assertInsideWorktree(targetPath) {
  const root = path.resolve(WORKTREE_ROOT);
  const target = path.resolve(targetPath);
  const prefix = root.endsWith(path.sep) ? root : root + path.sep;
  if (target !== root && !target.toLowerCase().startsWith(prefix.toLowerCase())) {
    fail('Refusing path outside worktree', { root, target });
  }
  return target;
}

function ensureDir(dirPath) {
  const safe = assertInsideWorktree(dirPath);
  fs.mkdirSync(safe, { recursive: true });
  return safe;
}

function resolvePlaywright() {
  const roots = playwrightResolveRoots();
  let testEntry;
  let resolveError;
  for (const root of roots) {
    try {
      testEntry = require.resolve('@playwright/test', { paths: [root] });
      break;
    } catch (error) {
      resolveError = error;
    }
  }
  if (!testEntry) {
    fail(
      'Could not resolve @playwright/test from repo apps/web (set OPENMUSIC_WEB_ROOT if node_modules lives elsewhere)',
      {
        roots,
        error: String(resolveError && resolveError.message ? resolveError.message : resolveError),
      },
    );
  }
  const testDir = path.dirname(testEntry);
  let playwrightEntry;
  try {
    playwrightEntry = require.resolve('playwright', { paths: [testDir, ...roots] });
  } catch (error) {
    fail('Could not resolve playwright via @playwright/test installation', String(error && error.message ? error.message : error));
  }
  // eslint-disable-next-line import/no-dynamic-require, global-require
  const playwrightTest = require(testEntry);
  // eslint-disable-next-line import/no-dynamic-require, global-require
  const playwright = require(playwrightEntry);
  if (!playwright || !playwright._electron) {
    fail('Resolved playwright package is missing _electron');
  }
  if (!playwright.chromium) {
    fail('Resolved playwright package is missing chromium');
  }
  return {
    testEntry,
    playwrightEntry,
    resolveRoots: roots,
    expect: playwrightTest.expect,
    electron: playwright._electron,
    chromium: playwright.chromium,
  };
}

function ensureExeExists(exePath) {
  const resolved = path.resolve(exePath);
  if (!fs.existsSync(resolved)) {
    evidence('missing_exe', resolved);
    fail(`Packaged app not found: ${resolved}`);
  }
  if (!fs.statSync(resolved).isFile()) {
    evidence('not_a_file', resolved);
    fail(`Packaged app path is not a file: ${resolved}`);
  }
  return resolved;
}

function sanitizeEnv(baseEnv, overrides) {
  const env = {};
  for (const [key, value] of Object.entries(baseEnv || {})) {
    if (value === undefined || value === null) continue;
    env[key] = String(value);
  }
  for (const [key, value] of Object.entries(overrides || {})) {
    if (value === undefined || value === null) delete env[key];
    else env[key] = String(value);
  }
  return env;
}

function createSandbox() {
  ensureDir(SANDBOX_PARENT);
  const id = `run-${Date.now().toString(36)}-${process.pid}`;
  const root = ensureDir(path.join(SANDBOX_PARENT, id));
  const appData = ensureDir(path.join(root, 'AppData', 'Roaming'));
  const localAppData = ensureDir(path.join(root, 'AppData', 'Local'));
  const dataDir = ensureDir(path.join(root, 'OpenMusicData'));
  const tempDir = ensureDir(path.join(root, 'Temp'));
  const artifactsDir = ensureDir(path.join(root, 'playwright-artifacts'));
  const logsDir = ensureDir(path.join(dataDir, 'logs'));
  return {
    id,
    root,
    appData,
    localAppData,
    dataDir,
    tempDir,
    artifactsDir,
    logsDir,
    portFile: path.join(logsDir, 'port.txt'),
    devToolsActivePortFile: path.join(dataDir, 'DevToolsActivePort'),
  };
}

function listExportFiles(dataDir) {
  const projectsRoot = path.join(dataDir, 'projects');
  if (!fs.existsSync(projectsRoot)) return [];
  const found = [];
  const stack = [projectsRoot];
  while (stack.length) {
    const current = stack.pop();
    let entries;
    try {
      entries = fs.readdirSync(current, { withFileTypes: true });
    } catch {
      continue;
    }
    for (const entry of entries) {
      const full = path.join(current, entry.name);
      if (entry.isDirectory()) stack.push(full);
      else if (entry.isFile() && full.includes(`${path.sep}exports${path.sep}`) && /\.wav$/i.test(entry.name)) {
        found.push(full);
      }
    }
  }
  return found;
}

function stopOwnedProcessTree(pid) {
  if (!pid || pid === process.pid) return Promise.resolve();
  if (process.platform !== 'win32') {
    try { process.kill(pid, 'SIGTERM'); } catch { /* already gone */ }
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    const killer = spawn('taskkill.exe', ['/PID', String(pid), '/T', '/F'], {
      windowsHide: true,
      stdio: 'ignore',
    });
    const timer = setTimeout(() => {
      try { killer.kill(); } catch { /* ignore */ }
      resolve();
    }, 5000);
    killer.once('error', () => {
      clearTimeout(timer);
      resolve();
    });
    killer.once('close', () => {
      clearTimeout(timer);
      resolve();
    });
  });
}

function shouldStopOwnedChild(child) {
  if (!child || !child.pid) return false;
  if (child.pid === process.pid) return false;
  return isLaunchedChildAlive(child);
}

function attachPageObservers(page, state) {
  page.on('request', (request) => {
    const url = request.url();
    if (!isAllowedRendererUrl(url)) state.externalRequests.push(url);
  });
  page.on('pageerror', (error) => {
    state.pageErrors.push(String(error && error.stack ? error.stack : error));
  });
  page.on('console', (msg) => {
    if (msg.type() === 'error') state.consoleErrors.push(msg.text());
  });
  page.addInitScript(() => {
    window.addEventListener('unhandledrejection', (event) => {
      const bucket = window.__omsUnhandledRejections || (window.__omsUnhandledRejections = []);
      bucket.push(String(event.reason && event.reason.stack ? event.reason.stack : event.reason));
    });
  }).catch(() => {
    // Window may already have started loading; rejection capture is best-effort.
  });
}

async function readUnhandledRejections(page) {
  try {
    return await page.evaluate(() => window.__omsUnhandledRejections || []);
  } catch {
    return [];
  }
}

function pageLooksLikeAppUiProbe() {
  const body = document.body && document.body.innerText ? document.body.innerText : '';
  return Boolean(
    document.querySelector('[aria-label="Current project"]')
    || document.querySelector('.backend-unavailable')
    || document.querySelector('.backend-mock')
    || document.querySelector('.first-project-card')
    || /Create project|Make something real/i.test(body),
  );
}

async function waitForAppWindow(electronApp, timeoutMs = 120000) {
  const deadline = Date.now() + timeoutMs;
  let lastCount = 0;
  while (Date.now() < deadline) {
    const windows = electronApp.windows();
    lastCount = windows.length;
    for (const win of windows) {
      try {
        const ready = await win.evaluate(pageLooksLikeAppUiProbe);
        if (ready) return win;
      } catch {
        // Window may be splash/data URL or mid-navigation.
      }
    }
    await sleep(250);
  }
  fail('Timed out waiting for main renderer window', { windowCount: lastCount, timeoutMs });
}

function collectBrowserPages(browser) {
  const pages = [];
  for (const context of browser.contexts()) {
    for (const page of context.pages()) pages.push(page);
  }
  return pages;
}

function attachBrowserObservers(browser, state) {
  const hookContext = (context) => {
    context.on('page', (page) => attachPageObservers(page, state));
    for (const page of context.pages()) attachPageObservers(page, state);
  };
  for (const context of browser.contexts()) hookContext(context);
  browser.on('context', hookContext);
}

async function waitForUiPage(browser, timeoutMs = 120000) {
  const deadline = Date.now() + timeoutMs;
  let lastCount = 0;
  while (Date.now() < deadline) {
    const pages = collectBrowserPages(browser);
    lastCount = pages.length;
    for (const page of pages) {
      try {
        const ready = await page.evaluate(pageLooksLikeAppUiProbe);
        if (ready) return page;
      } catch {
        // Page may be splash/devtools/about or mid-navigation.
      }
    }
    await sleep(250);
  }
  fail('Timed out waiting for main renderer page via CDP', { pageCount: lastCount, timeoutMs });
}

function parseDevToolsActivePort(contents) {
  const lines = String(contents == null ? '' : contents)
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
  if (!lines.length) {
    fail('DevToolsActivePort is empty');
  }
  const port = Number(lines[0]);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    fail('DevToolsActivePort first line is not a valid TCP port', { firstLine: lines[0] });
  }
  return {
    port,
    browserWsPath: lines[1] || null,
  };
}

function cdpHttpEndpoint(port) {
  return `http://127.0.0.1:${Number(port)}`;
}

function assertCdpEndpointIsLoopback(endpoint) {
  let url;
  try {
    url = new URL(endpoint);
  } catch (error) {
    fail('CDP endpoint is not a valid URL', { endpoint, error: String(error && error.message ? error.message : error) });
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    fail('CDP endpoint must use http(s)', { endpoint });
  }
  if (!isLoopbackHost(url.hostname)) {
    fail('Refusing non-loopback CDP endpoint', { endpoint, hostname: url.hostname });
  }
  return endpoint;
}

function clearStaleDevToolsActivePort(sandbox) {
  const portFile = sandbox.devToolsActivePortFile;
  assertInsideWorktree(portFile);
  if (fs.existsSync(portFile)) {
    fs.unlinkSync(portFile);
    evidence('cleared_stale_devtools_active_port', portFile);
  }
}

async function waitForDevToolsEndpoint(sandbox, options = {}) {
  const timeoutMs = options.timeoutMs == null ? 120000 : options.timeoutMs;
  const child = options.child || null;
  const portFile = sandbox.devToolsActivePortFile;
  const deadline = Date.now() + timeoutMs;
  let lastReadError = null;
  while (Date.now() < deadline) {
    if (child && !isLaunchedChildAlive(child)) {
      fail('Portable child exited before DevToolsActivePort appeared', {
        pid: child.pid,
        exitCode: child.exitCode,
        signalCode: child.signalCode,
        portFile,
      });
    }
    try {
      if (fs.existsSync(portFile)) {
        const contents = fs.readFileSync(portFile, 'utf8');
        const parsed = parseDevToolsActivePort(contents);
        const endpoint = assertCdpEndpointIsLoopback(cdpHttpEndpoint(parsed.port));
        return {
          port: parsed.port,
          browserWsPath: parsed.browserWsPath,
          endpoint,
          portFile,
        };
      }
    } catch (error) {
      if (error && error.failMessage) throw error;
      lastReadError = String(error && error.message ? error.message : error);
    }
    await sleep(250);
  }
  fail('Timed out waiting for DevToolsActivePort', {
    portFile,
    timeoutMs,
    lastReadError,
  });
}

async function launchApp(electron, exePath, sandbox) {
  const env = sanitizeEnv(process.env, {
    OPENMUSIC_DATA_DIR: sandbox.dataDir,
    APPDATA: sandbox.appData,
    LOCALAPPDATA: sandbox.localAppData,
  });
  const app = await electron.launch({
    executablePath: exePath,
    args: [],
    cwd: path.dirname(exePath),
    env,
    timeout: 120000,
    acceptDownloads: true,
    tracesDir: sandbox.artifactsDir,
  });
  const child = app.process();
  const pid = child && child.pid ? child.pid : null;
  evidence('launched_pid', pid);
  return { app, child, pid };
}

function launchPortableChild(exePath, sandbox) {
  clearStaleDevToolsActivePort(sandbox);
  const env = sanitizeEnv(process.env, {
    OPENMUSIC_DATA_DIR: sandbox.dataDir,
    APPDATA: sandbox.appData,
    LOCALAPPDATA: sandbox.localAppData,
    TEMP: sandbox.tempDir,
    TMP: sandbox.tempDir,
  });
  const child = spawn(exePath, [REMOTE_DEBUGGING_ARG], {
    cwd: path.dirname(exePath),
    env,
    windowsHide: true,
    stdio: 'ignore',
  });
  child.on('error', (error) => {
    evidence('portable_spawn_error', String(error && error.message ? error.message : error));
  });
  const pid = child.pid || null;
  evidence('launched_portable_pid', pid);
  evidence('portable_args', REMOTE_DEBUGGING_ARG);
  return { child, pid, browser: null };
}

async function attachPortableOverCdp(chromium, session, sandbox, timeoutMs = 120000) {
  let endpointInfo;
  try {
    endpointInfo = await waitForDevToolsEndpoint(sandbox, { timeoutMs, child: session.child });
  } catch (error) {
    evidence('portable_attach_timeout_or_error', String(error && error.failMessage ? error.failMessage : error));
    await closePortableSession(session);
    throw error;
  }
  evidence('cdp_endpoint', endpointInfo.endpoint);
  evidence('devtools_active_port_file', endpointInfo.portFile);
  try {
    const browser = await chromium.connectOverCDP(endpointInfo.endpoint);
    session.browser = browser;
    return { browser, endpointInfo };
  } catch (error) {
    evidence('portable_cdp_connect_error', String(error && error.message ? error.message : error));
    await closePortableSession(session);
    throw error;
  }
}

function isLaunchedChildAlive(child) {
  return Boolean(child && child.pid && child.exitCode === null && child.signalCode === null);
}

async function closeApp(session) {
  if (!session) return;
  let closeSucceeded = false;
  try {
    if (session.app) {
      await session.app.close();
      closeSucceeded = true;
    }
  } catch (error) {
    evidence('electron_close_error', String(error && error.message ? error.message : error));
  }
  // After a successful Electron close, never taskkill — PIDs can be reused.
  if (closeSucceeded) return;
  if (shouldStopOwnedChild(session.child)) {
    evidence('taskkill_owned_pid', session.child.pid);
    await stopOwnedProcessTree(session.child.pid);
  } else {
    evidence('taskkill_skipped', 'launched child not alive or missing; refusing unrelated PID kill');
  }
}

async function closePortableSession(session) {
  if (!session) return;
  if (session.browser) {
    try {
      await session.browser.close();
    } catch (error) {
      evidence('portable_browser_close_error', String(error && error.message ? error.message : error));
    }
    session.browser = null;
  }
  if (shouldStopOwnedChild(session.child)) {
    evidence('taskkill_owned_pid', session.child.pid);
    await stopOwnedProcessTree(session.child.pid);
  } else {
    evidence('taskkill_skipped', 'launched portable child not alive or missing; refusing unrelated PID kill');
  }
}

async function runMockFlow(page, expect, state) {
  await expect(page.locator('.backend-unavailable')).toBeVisible({ timeout: 120000 });
  await expect(page.locator('.backend-unavailable')).toContainText('local service is unavailable');
  await expect(page.locator('.backend-unavailable')).toContainText('will not switch to mock');
  const docsLink = page.getByRole('link', { name: /ACE-Step setup/ });
  await expect(docsLink).toBeVisible();
  // Do not click external docs links.
  evidence('ace_docs_link_href', await docsLink.getAttribute('href'));

  await page.getByRole('button', { name: 'Use mock mode' }).click();
  await expect(page.locator('.backend-mock')).toContainText('Mock mode is selected', { timeout: 60000 });
  await expect(page.locator('.backend-unavailable')).toHaveCount(0);

  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill(PROJECT_NAME);
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  await expect(page.getByLabel('Current project')).toHaveValue(/.+/);
  state.projectId = await page.getByLabel('Current project').inputValue();
  evidence('project_id', state.projectId);

  await page.getByLabel('Describe your song').fill(SONG_PROMPT);
  await page.getByRole('button', { name: /Generate song/ }).click();
  await expect(page.locator('.generation-card')).toBeVisible({ timeout: 60000 });
  await expect(page).toHaveURL(/\/songs\//, { timeout: 60000 });
  await expect(page.getByRole('tab', { name: 'Version 1' })).toBeVisible({ timeout: 60000 });
  await expect(page.locator('audio')).toHaveCount(1, { timeout: 60000 });

  const audio = page.locator('audio');
  await page.getByRole('button', { name: /Play song|Pause song/ }).click();
  if (await audio.evaluate((node) => node.paused)) {
    await page.getByRole('button', { name: /Play song/ }).click();
  }
  await expect.poll(async () => audio.evaluate((node) => node.currentTime), { timeout: 10000 }).toBeGreaterThan(0);

  await page.getByRole('button', { name: /New version/ }).first().click();
  await expect(page.getByRole('tab', { name: 'Version 2' })).toBeVisible({ timeout: 60000 });
  await expect(page.getByRole('tab', { name: 'Version 2' })).toHaveAttribute('aria-selected', 'true');
  await page.getByRole('tab', { name: 'Version 1' }).click();
  await expect(page.getByRole('tab', { name: 'Version 1' })).toHaveAttribute('aria-selected', 'true');

  await page.getByRole('button', { name: '↧ Export', exact: true }).click();
  const downloadPromise = page.waitForEvent('download', { timeout: 60000 }).catch(() => null);
  await page.getByRole('menuitem', { name: /WAV/ }).click();
  const download = await downloadPromise;
  if (download) {
    evidence('download_name', download.suggestedFilename());
    if (!/\.wav$/i.test(download.suggestedFilename())) {
      fail('Export download was not a WAV', download.suggestedFilename());
    }
  } else {
    evidence('download_event', 'none (checking on-disk export under sandbox data dir)');
  }
  await expect(page.getByText(/export started|provenance sidecar/i)).toBeVisible({ timeout: 60000 });

  const exportsOnDisk = listExportFiles(state.sandbox.dataDir);
  if (!exportsOnDisk.length) fail('No export WAV found under sandbox data directory after export');
  state.exportFiles = exportsOnDisk;
  evidence('export_files', exportsOnDisk.join(' | '));
}

async function verifyPersistence(page, expect, state) {
  await expect(page.getByLabel('Current project')).toHaveValue(state.projectId, { timeout: 120000 });
  const optionText = await page.locator(`select[aria-label="Current project"] option[value="${state.projectId}"]`).textContent();
  if (!optionText || !optionText.includes(PROJECT_NAME)) {
    fail('Persisted project option text mismatch', { optionText, expected: PROJECT_NAME });
  }
  evidence('persisted_project', `${state.projectId} (${optionText.trim()})`);

  for (const filePath of state.exportFiles) {
    if (!fs.existsSync(filePath)) fail('Export file missing after relaunch', filePath);
    const sidecar = filePath.replace(/\.wav$/i, '.json');
    if (!fs.existsSync(sidecar)) fail('Export provenance sidecar missing after relaunch', sidecar);
  }
  evidence('persisted_exports', `${state.exportFiles.length} wav(+json) still present`);
}

function assertCleanObservers(state, unhandled) {
  if (state.externalRequests.length) {
    fail('Non-loopback renderer request(s) observed', state.externalRequests);
  }
  if (state.pageErrors.length) fail('Renderer pageerror(s) observed', state.pageErrors);
  if (state.consoleErrors.length) fail('Renderer console error(s) observed', state.consoleErrors);
  if (unhandled.length) fail('Unhandled rejection(s) observed', unhandled);
  evidence('network_external_count', 0);
  evidence('pageerror_count', 0);
  evidence('console_error_count', 0);
  evidence('unhandled_rejection_count', 0);
}

async function runSelfTest() {
  console.log('Running smoke-packaged-flow --self-test (no packaged app launch).');
  evidence('default_exe', DEFAULT_EXE);
  evidence('default_portable_exe', DEFAULT_PORTABLE_EXE);
  evidence('default_web_app_root', DEFAULT_WEB_APP_ROOT);
  evidence('openmusic_web_root_env', process.env.OPENMUSIC_WEB_ROOT || '(unset)');
  const resolved = resolvePlaywright();
  evidence('playwright_resolve_roots', resolved.resolveRoots.join(' | '));
  evidence('playwright_test', resolved.testEntry);
  evidence('playwright', resolved.playwrightEntry);
  if (!resolved.chromium) fail('chromium missing from resolvePlaywright result');

  const unpackedArgs = parseArgs([]);
  if (unpackedArgs.portable !== false || unpackedArgs.exe !== DEFAULT_EXE) {
    fail('Default arg parse should select unpacked exe without --portable', unpackedArgs);
  }
  const portableArgs = parseArgs(['--portable']);
  if (!portableArgs.portable || portableArgs.exe !== DEFAULT_PORTABLE_EXE) {
    fail('parseArgs(--portable) should select default portable exe', portableArgs);
  }
  const portableOverride = parseArgs(['--portable', '--exe', 'D:\\fake\\OpenMusicStudio-portable.exe']);
  if (!portableOverride.portable || portableOverride.exe !== 'D:\\fake\\OpenMusicStudio-portable.exe') {
    fail('parseArgs(--portable --exe) override failed', portableOverride);
  }
  const exeEquals = parseArgs(['--exe=C:\\override\\app.exe']);
  if (exeEquals.portable || exeEquals.exe !== 'C:\\override\\app.exe') {
    fail('parseArgs(--exe=) failed', exeEquals);
  }
  evidence('portable_arg_parse_ok', 'default/portable/override/--exe=');

  const parsedPort = parseDevToolsActivePort('9333\n/devtools/browser/abc\n');
  if (parsedPort.port !== 9333 || parsedPort.browserWsPath !== '/devtools/browser/abc') {
    fail('parseDevToolsActivePort failed to parse port/path', parsedPort);
  }
  const endpoint = assertCdpEndpointIsLoopback(cdpHttpEndpoint(parsedPort.port));
  if (endpoint !== 'http://127.0.0.1:9333') {
    fail('cdpHttpEndpoint did not produce loopback HTTP URL', endpoint);
  }
  let badEndpointBlocked = false;
  try {
    assertCdpEndpointIsLoopback('http://example.com:9333');
  } catch {
    badEndpointBlocked = true;
  }
  if (!badEndpointBlocked) fail('assertCdpEndpointIsLoopback accepted a non-loopback host');
  let badPortBlocked = false;
  try {
    parseDevToolsActivePort('not-a-port\n');
  } catch {
    badPortBlocked = true;
  }
  if (!badPortBlocked) fail('parseDevToolsActivePort accepted a non-integer port');
  evidence('devtools_active_port_parse_ok', endpoint);

  if (!isLoopbackHost('127.0.0.1') || !isLoopbackHost('localhost') || !isLoopbackHost('::1')) {
    fail('isLoopbackHost rejected a loopback host');
  }
  if (isLoopbackHost('example.com') || isLoopbackHost('8.8.8.8')) {
    fail('isLoopbackHost accepted a non-loopback host');
  }
  if (!isAllowedRendererUrl('http://127.0.0.1:8000/api/health') || !isAllowedRendererUrl('data:text/html,hi')) {
    fail('isAllowedRendererUrl rejected an allowed URL');
  }
  if (isAllowedRendererUrl('https://github.com/ace-step/ACE-Step-1.5')) {
    fail('isAllowedRendererUrl accepted an external docs URL');
  }

  const inside = assertInsideWorktree(path.join(WORKTREE_ROOT, '.qa-sandbox', 'self-test-marker'));
  evidence('worktree_guard_ok', inside);
  let blocked = false;
  try {
    assertInsideWorktree('C:\\Windows\\Temp\\oms-should-block');
  } catch {
    blocked = true;
  }
  if (!blocked) fail('Worktree path guard failed to block an outside path');

  let missingFailed = false;
  try {
    ensureExeExists(path.join(WORKTREE_ROOT, '.qa-sandbox', 'missing-OpenMusic-Studio.exe'));
  } catch {
    missingFailed = true;
  }
  if (!missingFailed) fail('Missing-exe check did not fail visibly');

  let consoleAssertFailed = false;
  try {
    assertCleanObservers({
      externalRequests: [],
      pageErrors: [],
      consoleErrors: ['synthetic console error for self-test'],
    }, []);
  } catch {
    consoleAssertFailed = true;
  }
  if (!consoleAssertFailed) fail('consoleErrors assertion did not fail visibly');

  if (isLaunchedChildAlive({ pid: 1, exitCode: null, signalCode: null }) !== true) {
    fail('isLaunchedChildAlive should treat live child as alive');
  }
  if (isLaunchedChildAlive({ pid: 1, exitCode: 0, signalCode: null }) !== false) {
    fail('isLaunchedChildAlive should treat exited child as not alive');
  }
  if (isLaunchedChildAlive({ pid: 1, exitCode: null, signalCode: 'SIGTERM' }) !== false) {
    fail('isLaunchedChildAlive should treat signaled child as not alive');
  }
  if (shouldStopOwnedChild({ pid: process.pid, exitCode: null, signalCode: null }) !== false) {
    fail('shouldStopOwnedChild must refuse the current process pid');
  }
  if (shouldStopOwnedChild({ pid: 1, exitCode: null, signalCode: null }) !== true) {
    fail('shouldStopOwnedChild should allow a live owned child pid');
  }
  if (shouldStopOwnedChild({ pid: 1, exitCode: 1, signalCode: null }) !== false) {
    fail('shouldStopOwnedChild should refuse an exited child (PID reuse guard)');
  }
  evidence('owned_process_cleanup_guards_ok', 'alive/exited/self-pid');

  const sandbox = createSandbox();
  evidence('sandbox_data_dir', sandbox.dataDir);
  evidence('sandbox_temp_dir', sandbox.tempDir);
  if (!sandbox.dataDir.toLowerCase().startsWith(WORKTREE_ROOT.toLowerCase())) {
    fail('Sandbox data directory escaped the worktree', sandbox.dataDir);
  }
  if (!sandbox.tempDir.toLowerCase().startsWith(WORKTREE_ROOT.toLowerCase())) {
    fail('Sandbox temp directory escaped the worktree', sandbox.tempDir);
  }
  if (sandbox.devToolsActivePortFile !== path.join(sandbox.dataDir, 'DevToolsActivePort')) {
    fail('DevToolsActivePort path must live under OPENMUSIC_DATA_DIR', sandbox.devToolsActivePortFile);
  }

  console.log('SELFTEST PASSED');
  console.log('Full packaged command (run only after coordinator build; this task does not launch it):');
  console.log(`  node scripts/smoke-packaged-flow.cjs`);
  console.log(`  node scripts/smoke-packaged-flow.cjs --exe "<override-exe-path>"`);
  console.log(`  node scripts/smoke-packaged-flow.cjs --portable`);
  console.log(`  node scripts/smoke-packaged-flow.cjs --portable --exe "<override-portable-exe-path>"`);
  console.log('If apps/web has no node_modules here: set OPENMUSIC_WEB_ROOT to a project apps/web with Playwright installed.');
  console.log('Limitations: renderer request observation only; no recursive sandbox delete; no docs-link navigation; no weights/cloud; portable uses CDP attach via DevToolsActivePort.');
  return 0;
}

async function runFullSmoke(exePath) {
  const { expect, electron } = resolvePlaywright();
  const resolvedExe = ensureExeExists(exePath);
  evidence('exe', resolvedExe);
  const sandbox = createSandbox();
  evidence('sandbox_data_dir', sandbox.dataDir);

  const state = {
    sandbox,
    projectId: '',
    exportFiles: [],
    externalRequests: [],
    pageErrors: [],
    consoleErrors: [],
  };

  let session = null;
  try {
    session = await launchApp(electron, resolvedExe, sandbox);
    session.app.on('window', (page) => attachPageObservers(page, state));
    for (const existing of session.app.windows()) attachPageObservers(existing, state);

    let page = await waitForAppWindow(session.app);
    attachPageObservers(page, state);
    await runMockFlow(page, expect, state);
    let unhandled = await readUnhandledRejections(page);
    assertCleanObservers(state, unhandled);

    await closeApp(session);
    session = null;

    state.externalRequests = [];
    state.pageErrors = [];
    state.consoleErrors = [];
    session = await launchApp(electron, resolvedExe, sandbox);
    session.app.on('window', (win) => attachPageObservers(win, state));
    for (const existing of session.app.windows()) attachPageObservers(existing, state);
    page = await waitForAppWindow(session.app);
    attachPageObservers(page, state);
    await verifyPersistence(page, expect, state);
    unhandled = await readUnhandledRejections(page);
    assertCleanObservers(state, unhandled);

    console.log('PACKAGED MOCK-FLOW SMOKE PASSED');
    return 0;
  } finally {
    await closeApp(session);
    // Intentionally no recursive delete of the sandbox; leave evidence under .qa-sandbox/.
    evidence('sandbox_retained', sandbox.root);
  }
}

async function runPortableSmoke(exePath) {
  const { expect, chromium } = resolvePlaywright();
  const resolvedExe = ensureExeExists(exePath);
  evidence('mode', 'portable-cdp');
  evidence('exe', resolvedExe);
  const sandbox = createSandbox();
  evidence('sandbox_data_dir', sandbox.dataDir);
  evidence('sandbox_temp_dir', sandbox.tempDir);

  const state = {
    sandbox,
    projectId: '',
    exportFiles: [],
    externalRequests: [],
    pageErrors: [],
    consoleErrors: [],
  };

  let session = null;
  try {
    session = launchPortableChild(resolvedExe, sandbox);
    const attached = await attachPortableOverCdp(chromium, session, sandbox);
    attachBrowserObservers(attached.browser, state);

    let page = await waitForUiPage(attached.browser);
    attachPageObservers(page, state);
    await runMockFlow(page, expect, state);
    let unhandled = await readUnhandledRejections(page);
    assertCleanObservers(state, unhandled);

    await closePortableSession(session);
    session = null;

    state.externalRequests = [];
    state.pageErrors = [];
    state.consoleErrors = [];
    session = launchPortableChild(resolvedExe, sandbox);
    const reattached = await attachPortableOverCdp(chromium, session, sandbox);
    attachBrowserObservers(reattached.browser, state);
    page = await waitForUiPage(reattached.browser);
    attachPageObservers(page, state);
    await verifyPersistence(page, expect, state);
    unhandled = await readUnhandledRejections(page);
    assertCleanObservers(state, unhandled);

    console.log('PORTABLE MOCK-FLOW SMOKE PASSED');
    return 0;
  } finally {
    await closePortableSession(session);
    // Intentionally no recursive delete of the sandbox; leave evidence under .qa-sandbox/.
    evidence('sandbox_retained', sandbox.root);
  }
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.selfTest) return runSelfTest();
  if (args.portable) return runPortableSmoke(args.exe || DEFAULT_PORTABLE_EXE);
  return runFullSmoke(args.exe || DEFAULT_EXE);
}

main()
  .then((code) => {
    process.exitCode = code || 0;
  })
  .catch((error) => {
    const message = error && error.failMessage ? error.failMessage : (error && error.stack ? error.stack : String(error));
    console.error(`FAIL: ${message}`);
    process.exitCode = 1;
  });
