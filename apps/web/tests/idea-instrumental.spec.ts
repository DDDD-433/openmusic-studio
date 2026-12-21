import { test, expect, type APIRequestContext, type Page, type Request } from '@playwright/test';

function isSongPost(request: Request) {
  return request.method() === 'POST' && new URL(request.url()).pathname === '/api/songs';
}

async function waitForBackend(request: APIRequestContext) {
  await expect.poll(async () => {
    try {
      return (await request.get('/api/health')).status();
    } catch {
      return 0;
    }
  }, { timeout: 30000 }).toBe(200);
}

async function createProject(page: Page, name: string) {
  const created = page.waitForResponse((response) => response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/projects');
  await page.getByRole('button', { name: 'Create project' }).first().click();
  await page.getByLabel('Project name').fill(name);
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  const project = await (await created).json() as { id: string };
  await expect(page.getByLabel('Current project')).toHaveValue(project.id);
}

test('idea mode without lyrics sends an instrumental request', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'Idea instrumental');

  await expect(page.getByRole('note')).toContainText('Idea mode is instrumental; add lyrics in Custom for vocals.');
  await page.getByLabel('Describe your song').fill('warm instrumental synthwave with analog drums');

  const requestPromise = page.waitForRequest(isSongPost);
  await page.getByRole('button', { name: /Generate song/ }).click();
  const body = (await requestPromise).postDataJSON() as { lyrics?: unknown; instrumental?: unknown };

  expect(body.instrumental).toBe(true);
  expect(body.lyrics).toBe('[Instrumental]');
});

test('custom lyrics are sent as-is and keep instrumental off', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'Custom lyrics');

  await page.getByRole('tab', { name: /Custom/ }).click();
  const lyricsBox = page.locator('#lyrics');
  await expect(lyricsBox).toHaveAttribute('placeholder', 'Leave blank for instrumental.');
  await expect(page.getByRole('note')).toContainText('No lyrics: this request will be instrumental.');

  await page.getByLabel('Style direction').fill('sparse piano ballad');
  await lyricsBox.fill('[Verse]\nA line I actually wrote');
  await expect(page.getByRole('note')).toHaveCount(0);

  const requestPromise = page.waitForRequest(isSongPost);
  await page.getByRole('button', { name: /Generate song/ }).click();
  const body = (await requestPromise).postDataJSON() as { lyrics?: unknown; instrumental?: unknown };

  expect(body.instrumental).toBe(false);
  expect(body.lyrics).toBe('[Verse]\nA line I actually wrote');
});

test('explicit instrumental wins over supplied custom lyrics', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'Instrumental toggle');

  await page.getByRole('tab', { name: /Custom/ }).click();
  await page.getByLabel('Style direction').fill('driving electronic score');
  await page.locator('#lyrics').fill('Lyrics that should be ignored');
  const toggle = page.locator('label').filter({ has: page.getByRole('checkbox', { name: /Instrumental/ }) });
  await toggle.locator('.toggle-track').click();
  await expect(page.locator('#lyrics')).toBeDisabled();
  await expect(page.getByRole('note')).toHaveCount(0);

  const requestPromise = page.waitForRequest(isSongPost);
  await page.getByRole('button', { name: /Generate song/ }).click();
  const body = (await requestPromise).postDataJSON() as { lyrics?: unknown; instrumental?: unknown };

  expect(body.instrumental).toBe(true);
  expect(body.lyrics).toBe('[Instrumental]');
});
