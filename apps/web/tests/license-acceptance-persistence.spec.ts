import { expect, test, type APIRequestContext, type Page } from '@playwright/test';

const ACE_MODEL_ID = 'ace-step-1.5';

async function createProjectViaUi(page: Page, name: string): Promise<string> {
  const createdProject = page.waitForResponse(
    (response) => response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/projects',
  );
  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill(name);
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  const project = await (await createdProject).json() as { id: string };
  return project.id;
}

async function acceptAceLicenseOnPage(page: Page) {
  await page.getByRole('link', { name: /Models/ }).click();
  const ace = page.locator('article').filter({ has: page.getByRole('heading', { name: 'ACE-Step 1.5', exact: true }) });
  const acceptResponse = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST'
      && response.url().includes(`/api/models/${ACE_MODEL_ID}/accept-license`),
  );
  await ace.getByRole('button', { name: 'Accept license' }).click();
  await ace.getByRole('button', { name: 'I have read and accept' }).click();
  expect((await acceptResponse).status()).toBe(200);
}

async function waitForBackend(request: APIRequestContext) {
  await expect.poll(async () => {
    try {
      return (await request.get('/api/health')).status();
    } catch {
      return 0;
    }
  }, { timeout: 120000 }).toBe(200);
}

async function aceStepFromApi(request: APIRequestContext, projectId: string) {
  const response = await request.get(`/api/models?project_id=${encodeURIComponent(projectId)}`);
  expect(response.status()).toBe(200);
  const body = await response.json() as { items: Array<Record<string, unknown>> };
  const ace = body.items.find((item) => item.id === ACE_MODEL_ID);
  expect(ace, 'ace-step-1.5 in registry list').toBeTruthy();
  return ace!;
}

test('ACE-Step license acceptance survives reload; UI vs API on cold load', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);

  await page.goto('/');
  const createdProject = page.waitForResponse(
    (response) => response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/projects',
  );
  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill('License repro project');
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  const project = await (await createdProject).json() as { id: string };
  const projectId = project.id;
  await expect(page.getByLabel('Current project')).toHaveValue(projectId);

  await page.getByRole('link', { name: /Models/ }).click();
  const ace = page.locator('article').filter({ has: page.getByRole('heading', { name: 'ACE-Step 1.5', exact: true }) });
  await expect(ace.getByText(/Read and accept the archived license/)).toBeVisible();

  const acceptResponse = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST'
      && response.url().includes(`/api/models/${ACE_MODEL_ID}/accept-license`),
  );
  await ace.getByRole('button', { name: 'Accept license' }).click();
  await ace.getByRole('button', { name: 'I have read and accept' }).click();
  expect((await acceptResponse).status()).toBe(200);

  await expect(ace.getByText(/License snapshot accepted for this archive hash/)).toBeVisible();
  await expect(ace.getByText(/Read and accept the archived license/)).toHaveCount(0);

  const apiAfterAccept = await aceStepFromApi(request, projectId);
  test.info().annotations.push({
    type: 'api-after-accept',
    description: JSON.stringify({
      license_accepted: apiAfterAccept.license_accepted,
      license_snapshot_incomplete: apiAfterAccept.license_snapshot_incomplete,
    }),
  });
  expect(apiAfterAccept.license_accepted).toBe(true);

  await page.reload();
  await expect(page.getByLabel('Current project')).toHaveValue(projectId, { timeout: 30000 });

  const apiAfterReload = await aceStepFromApi(request, projectId);
  test.info().annotations.push({
    type: 'api-after-reload',
    description: JSON.stringify({
      license_accepted: apiAfterReload.license_accepted,
      license_snapshot_incomplete: apiAfterReload.license_snapshot_incomplete,
    }),
  });
  expect(apiAfterReload.license_accepted, 'API persistence after cold reload').toBe(true);

  await page.getByRole('link', { name: /Models/ }).click();
  const aceAfterReload = page.locator('article').filter({ has: page.getByRole('heading', { name: 'ACE-Step 1.5', exact: true }) });
  const showsAcceptedNote = await aceAfterReload.getByText(/License snapshot accepted for this archive hash/).isVisible().catch(() => false);
  const showsNeedsAcceptance = await aceAfterReload.getByText(/Read and accept the archived license/).isVisible().catch(() => false);

  const uiMismatch = apiAfterReload.license_accepted === true && showsNeedsAcceptance && !showsAcceptedNote;
  test.info().annotations.push({
    type: 'ui-after-reload',
    description: JSON.stringify({
      showsAcceptedNote,
      showsNeedsAcceptance,
      uiMismatchWithApi: uiMismatch,
    }),
  });

  if (uiMismatch) {
    throw new Error(
      'PRODUCT: Cold load shows stale license UI — API license_accepted=true but Models card still prompts acceptance',
    );
  }
  expect(showsAcceptedNote || !showsNeedsAcceptance).toBe(true);
});

test('slow project switch does not apply stale models for prior project', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);
  await page.goto('/');

  const acceptedId = await createProjectViaUi(page, 'Race project accepted');
  await acceptAceLicenseOnPage(page);
  expect((await aceStepFromApi(request, acceptedId)).license_accepted).toBe(true);

  const currentId = await createProjectViaUi(page, 'Race project current');
  await expect(page.getByLabel('Current project')).toHaveValue(currentId);

  await page.route('**/api/models?**', async (route, req) => {
    const url = new URL(req.url());
    if (url.searchParams.get('project_id') === acceptedId) {
      await new Promise((resolve) => setTimeout(resolve, 2500));
    }
    await route.continue();
  });

  const picker = page.getByLabel('Current project');
  await picker.selectOption(acceptedId);
  await picker.selectOption(currentId);
  await expect.poll(async () => (await aceStepFromApi(request, currentId)).license_accepted, { timeout: 30000 }).toBe(false);

  await page.getByRole('link', { name: /Models/ }).click();
  const ace = page.locator('article').filter({ has: page.getByRole('heading', { name: 'ACE-Step 1.5', exact: true }) });
  await expect(ace.getByText(/Read and accept the archived license/)).toBeVisible({ timeout: 30000 });
  await expect(ace.getByText(/License snapshot accepted for this archive hash/)).toHaveCount(0);
});

test('startup models fetch honors project selected before slow response completes', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);

  const bootstrap = await request.post('/api/projects', { data: { name: 'Startup race accepted' } });
  expect(bootstrap.status()).toBe(201);
  const acceptedId = (await bootstrap.json() as { id: string }).id;

  const aceForAccept = await aceStepFromApi(request, acceptedId);
  const acceptLicense = await request.post(`/api/models/${ACE_MODEL_ID}/accept-license`, {
    data: {
      license_hash: aceForAccept.license_snapshot_hash,
      project_id: acceptedId,
      confirmed: true,
    },
  });
  expect(acceptLicense.status()).toBe(200);

  const second = await request.post('/api/projects', { data: { name: 'Startup race current' } });
  expect(second.status()).toBe(201);
  const currentId = (await second.json() as { id: string }).id;

  await page.route('**/api/models?**', async (route, req) => {
    const url = new URL(req.url());
    if (url.searchParams.get('project_id') === acceptedId) {
      await new Promise((resolve) => setTimeout(resolve, 2500));
    }
    await route.continue();
  });

  await page.addInitScript((storedId) => {
    window.localStorage.setItem('openmusic-project', storedId);
  }, acceptedId);

  await page.goto('/');
  await page.getByLabel('Current project').selectOption(currentId);
  await expect(page.getByLabel('Current project')).toHaveValue(currentId, { timeout: 30000 });
  await expect.poll(async () => (await aceStepFromApi(request, currentId)).license_accepted, { timeout: 30000 }).toBe(false);

  await page.getByRole('link', { name: /Models/ }).click();
  const ace = page.locator('article').filter({ has: page.getByRole('heading', { name: 'ACE-Step 1.5', exact: true }) });
  await expect(ace.getByText(/Read and accept the archived license/)).toBeVisible({ timeout: 30000 });
});

test('failed models fetch surfaces warning without unhandled rejection', async ({ page, request }) => {
  test.setTimeout(120000);
  await waitForBackend(request);
  await page.goto('/');

  const unhandled: string[] = [];
  page.on('pageerror', (error) => unhandled.push(error.message));
  await page.addInitScript(() => {
    window.addEventListener('unhandledrejection', (event) => {
      (window as unknown as { __raceUnhandled?: string[] }).__raceUnhandled ??= [];
      (window as unknown as { __raceUnhandled: string[] }).__raceUnhandled.push(
        event.reason instanceof Error ? event.reason.message : String(event.reason),
      );
    });
  });

  await page.route('**/api/models?**', (route) => route.abort('failed'));

  const projectId = await createProjectViaUi(page, 'Models failure project');
  await expect(page.getByLabel('Current project')).toHaveValue(projectId);
  await expect(page.getByRole('status').filter({ hasText: /Could not load models|local API isn't running/i })).toBeVisible({ timeout: 30000 });

  const fromPage = await page.evaluate(() => (window as unknown as { __raceUnhandled?: string[] }).__raceUnhandled ?? []);
  expect(unhandled).toEqual([]);
  expect(fromPage).toEqual([]);
});