import { expect, test, type APIRequestContext, type Page, type Route } from '@playwright/test';

test.describe.configure({ mode: 'serial', timeout: 90_000 });

const MOSS_HINT =
  'MOSS-SoundEffect is not installed or its local service is not running';

async function waitForBackend(request: APIRequestContext) {
  await expect.poll(async () => {
    try {
      return (await request.get('/api/health')).status();
    } catch {
      return 0;
    }
  }, { timeout: 30000 }).toBe(200);
}

async function ensureProject(page: Page) {
  await page.goto('/');
  const projects = await page.request.get('/api/projects');
  if (projects.ok()) {
    const body = await projects.json() as { items: { id: string }[] };
    if (body.items.length) {
      await page.evaluate((id) => window.localStorage.setItem('openmusic-project', id), body.items[0].id);
      return body.items[0].id;
    }
  }
  const created = await page.request.post('/api/projects', { data: { name: `SFX QA ${Date.now()}` } });
  expect(created.status()).toBe(201);
  const project = await created.json() as { id: string };
  await page.evaluate((id) => window.localStorage.setItem('openmusic-project', id), project.id);
  return project.id;
}

async function openSfx(page: Page) {
  await page.goto('/sfx');
  await expect(page.getByRole('heading', { name: 'Sound effects' })).toBeVisible({ timeout: 15000 });
  await expect(page.locator('.sfx-page')).toBeVisible();
}

async function waitForSfxJob(request: APIRequestContext, jobId: string, status: string) {
  await expect.poll(async () => {
    const response = await request.get(`/api/sfx/jobs/${jobId}`);
    return (await response.json() as { status: string }).status;
  }, { timeout: 45000 }).toBe(status);
}

test('mock SFX generate shows mock label, honors duration and variants, and cancels', async ({ page }) => {
  await waitForBackend(page.request);
  await ensureProject(page);
  await openSfx(page);
  await expect(page.locator('.sfx-backend-chip')).toContainText('mock', { timeout: 15000 });

  await page.getByLabel('SFX prompt').fill('mechanical keyboard typing');
  const duration = page.getByLabel('Duration in seconds');
  await duration.focus();
  for (let step = 0; step < 7; step += 1) {
    await duration.press('ArrowLeft');
  }
  await expect(page.locator('.sfx-params .duration-number')).toContainText('3s');
  await page.getByLabel('More variants').click();
  await page.getByLabel('More variants').click();

  const post = page.waitForResponse((item) => item.request().method() === 'POST' && item.url().includes('/api/sfx'));
  await page.getByRole('button', { name: 'Generate SFX' }).click();
  const created = await (await post).json() as { job_id: string };

  await expect(page.getByRole('button', { name: 'Cancel' })).toBeVisible();
  await page.getByRole('button', { name: 'Cancel' }).click();
  await waitForSfxJob(page.request, created.job_id, 'cancelled');
  await expect.poll(async () => {
    const probe = await page.request.post('/api/sfx', {
      data: { prompt: 'slot probe', duration_s: 1, model_id: 'moss-sfx-2.0' },
      failOnStatusCode: false,
    });
    return probe.status();
  }).toBe(201);

  const post2 = page.waitForResponse((item) => item.request().method() === 'POST' && item.url().includes('/api/sfx'));
  await page.getByRole('button', { name: 'Generate SFX' }).click();
  const created2 = await (await post2).json() as { job_id: string };
  await waitForSfxJob(page.request, created2.job_id, 'succeeded');
  const job = await (await page.request.get(`/api/sfx/jobs/${created2.job_id}`)).json() as {
    asset_ids: string[];
    duration_s: number;
    mock_sfx: boolean;
  };
  expect(job.mock_sfx).toBe(true);
  expect(job.duration_s).toBe(3);
  expect(job.asset_ids.length).toBe(3);

  await expect(page.locator('.sfx-origin-label').first()).toContainText('mock sfx');
  await expect(page.getByRole('tab', { name: 'Variant 2' })).toBeVisible();
  await expect(page.locator('.sfx-results audio')).toBeVisible();
});

test('MOSS-unavailable models keep moss generate disabled until mock preview', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);

  await page.route('**/api/sfx/models**', async (route: Route) => {
    const upstream = await route.fetch();
    const body = await upstream.json() as Record<string, unknown>;
    await route.fulfill({
      json: {
        ...body,
        backend: 'moss',
        mock: false,
        items: (body.items as Array<Record<string, unknown>>).map((item) => (
          item.id === 'moss-sfx-2.0'
            ? { ...item, available: false, generation_available: false, active_backend: 'moss', install_hint: MOSS_HINT }
            : item
        )),
      },
    });
  });

  await openSfx(page);
  await expect(page.locator('.sfx-backend-chip')).toContainText('MOSS unavailable');
  await page.getByLabel('SFX prompt').fill('glass shatter');
  await expect(page.getByRole('button', { name: 'Generate SFX' })).toBeDisabled();
  await expect(page.getByRole('status').filter({ hasText: MOSS_HINT })).toBeVisible();
  await page.getByRole('button', { name: 'Use mock SFX preview' }).click();
  await expect(page.locator('.backend-mock.sfx-mock-preview')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Generate SFX' })).toBeEnabled();

  const overrideProbe = await page.request.post('/api/sfx', {
    data: {
      project_id: projectId,
      prompt: 'explicit mock override probe',
      duration_s: 1,
      model_id: 'moss-sfx-2.0',
      backend: 'mock',
    },
  });
  expect(overrideProbe.status()).toBe(201);
  const probeJob = (await overrideProbe.json() as { job_id: string }).job_id;
  await waitForSfxJob(page.request, probeJob, 'succeeded');
  const probeStatus = await (await page.request.get(`/api/sfx/jobs/${probeJob}`)).json() as {
    mock_sfx: boolean;
    backend: string;
  };
  expect(probeStatus.backend).toBe('mock');
  expect(probeStatus.mock_sfx).toBe(true);

  const postWait = page.waitForRequest(
    (item) => item.method() === 'POST' && item.url().includes('/api/sfx'),
  );
  const responseWait = page.waitForResponse(
    (item) => item.request().method() === 'POST' && item.url().includes('/api/sfx'),
  );
  await page.getByRole('button', { name: 'Generate SFX' }).click();
  const createRequest = await postWait;
  const createResponse = await responseWait;
  expect(createResponse.status()).toBe(201);
  const posted = createRequest.postDataJSON() as { backend?: string; prompt: string };
  expect(posted.backend).toBe('mock');
  expect(posted.prompt).toBe('glass shatter');
  const created = await createResponse.json() as { job_id: string };
  await waitForSfxJob(page.request, created.job_id, 'succeeded');
  const job = await (await page.request.get(`/api/sfx/jobs/${created.job_id}`)).json() as {
    mock_sfx: boolean;
    backend: string;
  };
  expect(job.backend).toBe('mock');
  expect(job.mock_sfx).toBe(true);
  await expect(page.locator('.sfx-origin-label').first()).toContainText('mock sfx');
  await page.unroute('**/api/sfx/models**');
});

test('MOSS-healthy route shows real label when server reports non-mock output', async ({ page }) => {
  await waitForBackend(page.request);
  await ensureProject(page);
  await page.route('**/api/sfx/models**', async (route: Route) => {
    const upstream = await route.fetch();
    const body = await upstream.json() as Record<string, unknown>;
    await route.fulfill({
      json: {
        ...body,
        backend: 'moss',
        mock: false,
        items: (body.items as Array<Record<string, unknown>>).map((item) => (
          item.id === 'moss-sfx-2.0'
            ? { ...item, available: true, generation_available: true, active_backend: 'moss', install_hint: null }
            : item
        )),
      },
    });
  });
  await page.route('**/api/sfx/jobs/*', async (route: Route) => {
    if (route.request().method() !== 'GET') {
      await route.continue();
      return;
    }
    const upstream = await route.fetch();
    const body = await upstream.json() as Record<string, unknown>;
    if (body.status === 'succeeded') {
      await route.fulfill({ json: { ...body, backend: 'moss', mock: false, mock_sfx: false } });
      return;
    }
    await route.fulfill({ json: body });
  });
  await openSfx(page);
  await expect(page.locator('.sfx-backend-chip')).toContainText('MOSS local service');
  await page.getByLabel('SFX prompt').fill('whoosh transition');
  await expect(page.getByRole('button', { name: 'Generate SFX' })).toBeEnabled();
  const post = page.waitForResponse((item) => item.request().method() === 'POST' && item.url().includes('/api/sfx'));
  await page.getByRole('button', { name: 'Generate SFX' }).click();
  const created = await (await post).json() as { job_id: string };
  await waitForSfxJob(page.request, created.job_id, 'succeeded');
  await expect(page.locator('.sfx-origin-label').first()).toContainText('MOSS SFX');
  await page.unroute('**/api/sfx/models**');
  await page.unroute('**/api/sfx/jobs/*');
});

test('Tier B SFX model is gated with Settings guidance', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);
  await page.request.patch(`/api/projects/${projectId}`, {
    data: { settings: { enable_restricted_models: false, commercial_mode: true } },
  });
  await page.goto('/');
  await openSfx(page);
  await page.getByRole('button', { name: /Restricted SFX models/ }).click();
  await expect(page.getByText('Enable restricted models before selecting this model')).toBeVisible();
  await expect(page.locator('.restricted-warning').getByRole('link', { name: 'Settings' })).toBeVisible();
  const stable = page.getByRole('button', { name: /Stable Audio 3\.0 Small SFX/i });
  await expect(stable).toBeVisible();
  await stable.click();
  await expect(page.getByRole('button', { name: 'Generate SFX' })).toBeDisabled();
  await page.goto('/settings');
  await expect(page.getByLabel('Enable restricted models')).toBeVisible();
  const patch = await page.request.patch(`/api/projects/${projectId}`, {
    data: { settings: { enable_restricted_models: true, commercial_mode: true } },
  });
  expect(patch.ok()).toBeTruthy();
  await page.goto('/');
  await openSfx(page);
  await expect.poll(async () => {
    const models = await page.request.get(`/api/sfx/models?project_id=${projectId}`);
    const stable = (await models.json() as { items: { id: string; allowed: boolean; generation_available: boolean }[] }).items
      .find((item) => item.id === 'stable-audio-3-small-sfx');
    return stable?.allowed === true && stable?.generation_available === true;
  }).toBe(true);
  await page.getByRole('button', { name: /Restricted SFX models/ }).click();
  await page.getByRole('button', { name: /Stable Audio 3\.0 Small SFX/i }).click();
  await page.getByLabel('SFX prompt').fill('retro laser zap');
  await expect(page.locator('.sfx-generate-blocked')).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Generate SFX' })).toBeEnabled();
});

test('SFX library filters, search, play, and delete', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);
  const token = `p5lib-${Date.now()}`;
  for (const prompt of [`${token} rain on window`, `${token} thunder rumble`, `${token} rain on metal`]) {
    const response = await page.request.post('/api/sfx', {
      data: {
        project_id: projectId,
        prompt,
        duration_s: 2,
        model_id: prompt.startsWith('rain') ? 'moss-sfx-2.0' : 'moss-sfx-2.0',
        seed: prompt.length,
      },
    });
    expect(response.status()).toBe(201);
    await waitForSfxJob(page.request, (await response.json() as { job_id: string }).job_id, 'succeeded');
  }
  await openSfx(page);
  await page.getByLabel('Library scope').selectOption('project');
  await expect.poll(async () => page.locator('.sfx-library-row').count(), { timeout: 15000 }).toBeGreaterThanOrEqual(3);
  await page.getByLabel('Search SFX library').fill(`${token} rain`);
  await expect.poll(async () => page.locator('.sfx-library-row').count(), { timeout: 10_000 }).toBe(2);
  await page.getByLabel('Search SFX library').fill('');
  await page.getByLabel('Filter by SFX model').selectOption('moss-sfx-2.0');
  await expect.poll(async () => page.locator('.sfx-library-row').count()).toBeGreaterThanOrEqual(2);
  page.once('dialog', (dialog) => { void dialog.accept(); });
  const before = await page.locator('.sfx-library-row').count();
  await page.locator('.sfx-library-row').first().getByRole('button', { name: /Delete/ }).click();
  await expect.poll(async () => page.locator('.sfx-library-row').count()).toBe(before - 1);
  await page.locator('.sfx-library-row').first().getByRole('button', { name: 'Play' }).click();
  await expect(page.locator('.sfx-library-audio')).toHaveJSProperty('paused', false);
});

test('Sound route lazy-loads from the sidebar', async ({ page }) => {
  await waitForBackend(page.request);
  await page.goto('/');
  await page.getByRole('link', { name: 'Sound' }).click();
  await expect(page).toHaveURL(/\/sfx$/);
  await expect(page.getByRole('heading', { name: 'Sound effects' })).toBeVisible();
});