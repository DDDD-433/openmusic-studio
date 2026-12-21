import { readFile } from 'node:fs/promises';
import { test, expect, type APIRequestContext } from '@playwright/test';

async function waitForBackend(request: APIRequestContext) {
  await expect.poll(async () => {
    try {
      return (await request.get('/api/health')).status();
    } catch {
      return 0;
    }
  }, { timeout: 30000 }).toBe(200);
}

test('local mock music workflow', async ({ page, request }) => {
  test.setTimeout(60000);
  await waitForBackend(request);
  const external: string[] = [];
  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url());
    if (!['127.0.0.1', 'localhost'].includes(url.hostname)) {
      external.push(url.toString());
      await route.abort();
    } else await route.continue();
  });
  await page.goto('/');
  const createdProject = page.waitForResponse((response) => response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/projects');
  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill('Smoke project');
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  const project = await (await createdProject).json() as { id: string };
  await expect(page.getByLabel('Current project')).toHaveValue(project.id);
  await page.getByLabel('Describe your song').fill('warm indie pop with acoustic guitar');
  await page.getByRole('button', { name: /Generate song/ }).click();
  await expect(page.locator('.generation-card')).toBeVisible();
  await expect(page).toHaveURL(/\/songs\//, { timeout: 40_000 });
  await expect(page.getByRole('tab', { name: 'Version 1' })).toBeVisible();
  await expect(page.locator('audio')).toHaveCount(1);
  const audio = page.locator('audio');
  await page.getByRole('button', { name: /Play song|Pause song/ }).click();
  if (await audio.evaluate((node: HTMLAudioElement) => node.paused)) {
    await page.getByRole('button', { name: /Play song/ }).click();
  }
  await expect.poll(() => audio.evaluate((node: HTMLAudioElement) => node.currentTime), { timeout: 5000 }).toBeGreaterThan(0);
  await page.getByRole('button', { name: /New version/ }).first().click();
  await expect(page.getByRole('tab', { name: 'Version 2' })).toBeVisible({ timeout: 40_000 });
  await expect(page.getByRole('tab', { name: 'Version 2' })).toHaveAttribute('aria-selected', 'true');
  await page.getByRole('tab', { name: 'Version 1' }).click();
  await expect(page.getByRole('tab', { name: 'Version 1' })).toHaveAttribute('aria-selected', 'true');
  await page.getByRole('button', { name: '↧ Export', exact: true }).click();
  const downloadPromise = page.waitForEvent('download');
  await page.getByRole('menuitem', { name: /WAV/ }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toMatch(/\.wav$/);
  await page.getByRole('button', { name: 'Close player' }).click();
  await page.getByRole('link', { name: /Settings/ }).click();
  await page.locator('label').filter({ has: page.getByRole('checkbox', { name: 'Enable restricted models' }) }).locator('.toggle-track').click();
  await expect(page.getByRole('checkbox', { name: 'Enable restricted models' })).toBeChecked();
  const settingsSaved = page.waitForResponse((response) => response.request().method() === 'PATCH' && response.url().includes('/api/projects/'));
  await page.getByRole('button', { name: 'Save changes' }).click();
  expect((await settingsSaved).status()).toBe(200);
  await expect(page.getByText('Saved ✓')).toBeVisible();
  await page.getByRole('link', { name: /Models/ }).click();
  const ace = page.locator('article').filter({ has: page.getByRole('heading', { name: 'ACE-Step 1.5', exact: true }) });
  await expect(ace.getByText(/Read and accept the archived license/)).toBeVisible();
  const licensePopup = page.waitForEvent('popup');
  await ace.getByRole('link', { name: /View license/ }).click();
  const licensePage = await licensePopup;
  await licensePage.waitForLoadState();
  await expect(licensePage.locator('body')).toContainText('BEGIN PROVENANCE');
  await expect(licensePage.locator('body')).not.toContainText('INCOMPLETE — REPLACE WITH FULL LICENSE TEXT BEFORE SHIPPING');
  expect(licensePage.url()).toContain('/api/licenses/ace-step-1.5');
  await page.getByRole('button', { name: /Restricted models/ }).click();
  const levo = page.locator('article').filter({ has: page.getByRole('heading', { name: 'LeVo 2 / SongGeneration 2' }) });
  await expect(levo.getByText(/Academic, research and education purposes only/)).toBeVisible();
  await expect(levo.getByText('Blocked in commercial mode')).toBeVisible();
  const projectId = await page.getByLabel('Current project').inputValue();
  const denied = await page.request.post('/api/songs', { data: { project_id: projectId, title: 'Test', prompt: 'test', model_id: 'levo-2' } });
  expect(denied.status()).toBe(403);
  expect(external).toEqual([]);
});

test('unavailable ACE-Step is explicit and never falls back', async ({ page }) => {
  await page.route('**/api/health', (route) => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({ status: 'ok', backends: {
      music: 'acestep', music_available: false, music_url: 'http://127.0.0.1:8001',
    } }),
  }));
  await page.goto('/');
  const panel = page.locator('.backend-unavailable');
  await expect(panel).toContainText('local service is unavailable');
  await expect(panel).toContainText('will not switch to mock');
  await expect(panel.getByRole('link', { name: /ACE-Step setup/ })).toHaveAttribute(
    'href', 'https://github.com/ace-step/ACE-Step-1.5',
  );
  await expect(page.getByRole('button', { name: /Generate song/ })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Create demo project' })).toHaveCount(0);
});

test('empty mock workspace starts a demo without generating until asked', async ({ page, request }) => {
  test.setTimeout(60000);
  await waitForBackend(request);

  // Keep first-run UI deterministic alongside tests sharing the mock server.
  // Project creation, song generation and the WAV download all reach the real API.
  await page.route('**/api/projects', (route) => {
    if (route.request().method() === 'GET') return route.fulfill({ json: { items: [] } });
    return route.continue();
  });
  const songRequests: unknown[] = [];
  page.on('request', (req) => {
    if (req.method() === 'POST' && new URL(req.url()).pathname === '/api/songs') {
      songRequests.push(req.postDataJSON());
    }
  });

  await page.goto('/');
  const starter = page.getByRole('button', { name: 'Create demo project', exact: true });
  await expect(starter).toBeVisible();
  const draft = page.getByLabel('Describe your song');
  await draft.fill('Keep my existing draft');
  await expect(starter).toHaveCount(0);
  await draft.clear();

  const projectResponse = page.waitForResponse((response) =>
    response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/projects'
  );
  await starter.click();
  const response = await projectResponse;
  expect(response.ok()).toBeTruthy();
  const project = await response.json() as { id: string; name: string };
  expect(project.name).toBe('Studio walkthrough');
  await expect(page.getByLabel('Current project')).toHaveValue(project.id);
  await expect(draft).toBeFocused();
  await expect(draft).toHaveValue(/Soft electric piano/);
  expect(songRequests).toEqual([]);

  await draft.fill('My edited demo prompt');
  await page.getByRole('button', { name: /Generate song/ }).click();
  await expect(page).toHaveURL(/\/songs\//, { timeout: 40000 });
  expect(songRequests).toHaveLength(1);
  expect(songRequests[0]).toMatchObject({
    project_id: project.id,
    prompt: 'My edited demo prompt',
    instrumental: true,
    params: { duration_s: 10, variants: 1 },
  });
  await expect(page.getByRole('tab', { name: 'Version 1' })).toBeVisible();
  await page.getByRole('button', { name: '↧ Export', exact: true }).click();
  const downloadPromise = page.waitForEvent('download');
  await page.getByRole('menuitem', { name: /WAV/ }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toMatch(/\.wav$/);
  expect(await download.failure()).toBeNull();
  const wav = await readFile(await download.path());
  expect(wav.subarray(0, 4).toString()).toBe('RIFF');
  expect(wav.subarray(8, 12).toString()).toBe('WAVE');
});
