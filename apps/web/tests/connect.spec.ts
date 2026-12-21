import { expect, test, type Page, type Route } from '@playwright/test';

type Backend = 'mock' | 'acestep';

interface BackendRequest {
  method: string;
  path: string;
  body?: unknown;
}

async function mockLocalApi(page: Page, initialBackend: Backend, initialAceAvailable = false) {
  let selectedBackend = initialBackend;
  let aceAvailable = initialAceAvailable;
  const requests: BackendRequest[] = [];

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    const path = url.pathname;
    let body: unknown;
    if (method === 'POST') {
      try { body = request.postDataJSON(); } catch { body = request.postData(); }
    }
    requests.push({ method, path, body });

    if (method === 'GET' && path === '/api/health') {
      await route.fulfill({ json: {
        status: 'ok',
        version: '1.0.0',
        backends: {
          music: selectedBackend,
          music_available: selectedBackend === 'mock' || aceAvailable,
          music_url: selectedBackend === 'acestep' ? 'http://127.0.0.1:8001' : undefined,
          music_error: selectedBackend === 'acestep' && !aceAvailable ? 'ACE-Step did not respond.' : null,
        },
      } });
      return;
    }

    if (method === 'POST' && path === '/api/backend') {
      const music = (body as { music?: Backend } | undefined)?.music;
      if (music !== 'mock' && music !== 'acestep') {
        await route.fulfill({ status: 422, json: { error: { message: 'Invalid music backend.' } } });
        return;
      }
      selectedBackend = music;
      await route.fulfill({ json: {
        status: 'ok',
        version: '1.0.0',
        backends: { music: selectedBackend, music_available: selectedBackend === 'mock' || aceAvailable },
      } });
      return;
    }

    if (method === 'GET' && path === '/api/projects') {
      await route.fulfill({ json: { items: [], total: 0 } });
      return;
    }
    if (method === 'GET' && path === '/api/models') {
      await route.fulfill({ json: { items: [], total: 0 } });
      return;
    }
    if (method === 'GET' && path === '/api/system') {
      await route.fulfill({ json: { platform: 'test', ffmpeg: { found: false } } });
      return;
    }

    await route.fulfill({ status: 404, json: { error: { message: `Unexpected local API request: ${method} ${path}` } } });
  });

  return {
    requests,
    setAceAvailable(available: boolean) { aceAvailable = available; },
  };
}

test('unavailable ACE-Step stays selected and offers explicit retry or mock mode', async ({ page }) => {
  const api = await mockLocalApi(page, 'acestep');
  await page.goto('/');

  await expect(page.locator('.backend-unavailable')).toContainText('ACE-Step is selected');
  await expect(page.locator('.backend-chip')).toContainText('ACE-Step unavailable');
  await expect(page.getByRole('button', { name: 'Check again' })).toBeEnabled();
  await expect(page.getByRole('button', { name: 'Use mock mode' })).toBeEnabled();
  expect(api.requests.filter((item) => item.path === '/api/backend')).toHaveLength(0);
});

test('Check again re-reads health and updates the ACE-Step connection state', async ({ page }) => {
  const api = await mockLocalApi(page, 'acestep');
  await page.goto('/');
  await expect(page.locator('.backend-unavailable')).toBeVisible();
  const initialHealthRequests = api.requests.filter((item) => item.method === 'GET' && item.path === '/api/health').length;
  api.setAceAvailable(true);

  await page.getByRole('button', { name: 'Check again' }).click();

  await expect(page.locator('.backend-unavailable')).toHaveCount(0);
  await expect(page.locator('.backend-chip')).toContainText('ACE-Step engine');
  expect(api.requests.filter((item) => item.method === 'GET' && item.path === '/api/health')).toHaveLength(initialHealthRequests + 1);
  expect(api.requests.filter((item) => item.path === '/api/backend')).toHaveLength(0);
});

test('Use mock mode explicitly switches the backend and refreshes its health', async ({ page }) => {
  const api = await mockLocalApi(page, 'acestep');
  await page.goto('/');
  await expect(page.locator('.backend-unavailable')).toBeVisible();

  await page.getByRole('button', { name: 'Use mock mode' }).click();

  await expect(page.locator('.backend-chip')).toContainText('Mock engine');
  await expect(page.locator('.backend-unavailable')).toHaveCount(0);
  await expect(page.locator('.backend-mock')).toContainText('Mock mode is selected');
  const switchRequestIndex = api.requests.findIndex((item) => item.method === 'POST' && item.path === '/api/backend');
  expect(api.requests[switchRequestIndex]?.body).toEqual({ music: 'mock' });
  expect(api.requests.slice(switchRequestIndex + 1)).toContainEqual(expect.objectContaining({ method: 'GET', path: '/api/health' }));
});

test('Connect ACE-Step is available from mock mode and preserves an unavailable real selection', async ({ page }) => {
  const api = await mockLocalApi(page, 'mock');
  await page.goto('/');
  await expect(page.locator('.backend-mock')).toBeVisible();

  await page.getByRole('button', { name: 'Connect ACE-Step' }).click();

  await expect(page.locator('.backend-chip')).toContainText('ACE-Step unavailable');
  await expect(page.locator('.backend-unavailable')).toBeVisible();
  const switchRequestIndex = api.requests.findIndex((item) => item.method === 'POST' && item.path === '/api/backend');
  expect(api.requests[switchRequestIndex]?.body).toEqual({ music: 'acestep' });
  expect(api.requests.slice(switchRequestIndex + 1)).toContainEqual(expect.objectContaining({ method: 'GET', path: '/api/health' }));
});

test('a new project stays selected when slower startup requests finish after it is created', async ({ page }) => {
  let releaseStartupMetadata = () => {};
  const startupMetadata = new Promise<void>((resolve) => { releaseStartupMetadata = resolve; });
  const createdProjectId = 'project-created-during-startup';

  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();

    if (method === 'GET' && path === '/api/projects') {
      await route.fulfill({ json: { items: [], total: 0 } });
      return;
    }
    if (method === 'POST' && path === '/api/projects') {
      const { name } = request.postDataJSON() as { name: string };
      await route.fulfill({ status: 201, json: { id: createdProjectId, name } });
      return;
    }
    if (method === 'GET' && ['/api/models', '/api/health', '/api/system'].includes(path)) {
      await startupMetadata;
      const json = path === '/api/models'
        ? { items: [], total: 0 }
        : path === '/api/health'
          ? { status: 'ok', backends: { music: 'mock', music_available: true } }
          : { platform: 'test', ffmpeg: { found: false } };
      await route.fulfill({ json });
      return;
    }

    await route.fulfill({ status: 404, json: { error: { message: `Unexpected local API request: ${method} ${path}` } } });
  });

  await page.goto('/');
  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill('Startup race check');
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  const projectPicker = page.getByLabel('Current project');
  await expect(projectPicker).toHaveValue(createdProjectId);

  releaseStartupMetadata();
  await expect(page.locator('.backend-chip')).toContainText('Mock engine');
  await expect(projectPicker).toHaveValue(createdProjectId);
  await expect(projectPicker).toContainText('Startup race check');
});
