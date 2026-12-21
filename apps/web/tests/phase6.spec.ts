import { expect, test, type APIRequestContext, type Page, type Route } from '@playwright/test';
import { VOCAL_CLONE_CONSENT_STATEMENT } from '../src/features/vocal/constants';

test.describe.configure({ mode: 'serial', timeout: 120_000 });

const KOKORO_HINT =
  'Kokoro-82M is not installed or its local TTS service is not running';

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
  const created = await page.request.post('/api/projects', { data: { name: `Narration QA ${Date.now()}` } });
  expect(created.status()).toBe(201);
  const project = await created.json() as { id: string };
  await page.evaluate((id) => window.localStorage.setItem('openmusic-project', id), project.id);
  return project.id;
}

async function openNarrate(page: Page) {
  await page.goto('/narrate');
  await expect(page.locator('.narrate-page h1')).toHaveText('Narration', { timeout: 15000 });
  await expect(page.locator('.narrate-page')).toBeVisible();
}

async function waitForTtsJob(request: APIRequestContext, jobId: string, status: string) {
  await expect.poll(async () => {
    const response = await request.get(`/api/tts/jobs/${jobId}`);
    return (await response.json() as { status: string }).status;
  }, { timeout: 45000 }).toBe(status);
}

function parseSrtDurations(srt: string): number[] {
  const blocks = srt.trim().split(/\n\n+/);
  const durations: number[] = [];
  for (const block of blocks) {
    const lines = block.split('\n');
    const timing = lines.find((line) => line.includes('-->'));
    if (!timing) continue;
    const [start, end] = timing.split('-->').map((part) => part.trim());
    const toSeconds = (stamp: string) => {
      const [h, m, rest] = stamp.split(':');
      const [s, ms] = rest.split(',');
      return Number(h) * 3600 + Number(m) * 60 + Number(s) + Number(ms) / 1000;
    };
    durations.push(toSeconds(end) - toSeconds(start));
  }
  return durations;
}

test('script segment preview shows mock-labeled clip', async ({ page }) => {
  await waitForBackend(page.request);
  await ensureProject(page);
  await openNarrate(page);
  await expect(page.locator('.narrate-backend-chip')).toContainText('mock', { timeout: 15000 });

  await page.getByLabel('Narration script').fill('First sentence here. Second one follows!');
  await expect(page.locator('.narrate-sentence-chip')).toHaveCount(2);
  await expect(page.getByText('basic splitter')).toBeVisible();

  await page.locator('.narrate-sentence-chip').first().getByRole('button', { name: 'Preview' }).click();
  await expect.poll(async () => page.locator('.narrate-origin-label').count()).toBeGreaterThan(0);
  await expect(page.locator('.narrate-origin-label').first()).toContainText('mock speech');
  await expect(page.locator('.narrate-preview-audio')).toHaveJSProperty('paused', false);
});

test('full narration renders sequentially and SRT uses measured durations', async ({ page }) => {
  await waitForBackend(page.request);
  await ensureProject(page);
  await openNarrate(page);
  const script = 'Alpha sentence one. Beta sentence two. Gamma sentence three.';
  await page.getByLabel('Narration script').fill(script);
  await expect(page.locator('.narrate-sentence-chip')).toHaveCount(3);

  await page.getByRole('button', { name: 'Render full narration' }).click();
  await expect(page.getByText('Full narration ready.')).toBeVisible({ timeout: 90000 });
  await expect(page.locator('.narrate-playlist-items li')).toHaveCount(3);

  const measured = await page.locator('.narrate-playlist-items li[data-duration-s]').evaluateAll((nodes) =>
    nodes.map((node) => Number(node.getAttribute('data-duration-s'))),
  );
  expect(measured.length).toBe(3);
  const assetDurations: number[] = [];
  for (const duration of measured) {
    const assetId = await page.locator('.narrate-playlist-items li').nth(assetDurations.length).getAttribute('data-asset-id');
    expect(assetId).toBeTruthy();
    const asset = await (await page.request.get(`/api/assets/${assetId}`)).json() as { duration_s: number };
    expect(Math.abs(asset.duration_s - duration)).toBeLessThan(0.001);
    assetDurations.push(asset.duration_s);
  }

  await page.getByRole('button', { name: 'Play playlist in order' }).click();
  await expect(page.locator('.narrate-playlist-audio')).toHaveJSProperty('paused', false);

  const [srtDownload] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Download SRT' }).click(),
  ]);
  const srt = await srtDownload.createReadStream();
  let srtText = '';
  if (srt) {
    for await (const chunk of srt) srtText += chunk.toString();
  }
  const srtDurations = parseSrtDurations(srtText);
  expect(srtDurations.length).toBe(3);
  for (let i = 0; i < 3; i += 1) {
    expect(Math.abs(srtDurations[i] - assetDurations[i])).toBeLessThan(0.05);
  }

  const [vttDownload] = await Promise.all([
    page.waitForEvent('download'),
    page.getByRole('button', { name: 'Download VTT' }).click(),
  ]);
  const vtt = await vttDownload.createReadStream();
  let vttText = '';
  if (vtt) {
    for await (const chunk of vtt) vttText += chunk.toString();
  }
  expect(vttText.startsWith('WEBVTT')).toBe(true);
  expect(vttText).toContain('Alpha sentence one.');
});

test('Kokoro-unavailable chip and mock preview sends backend mock on POST', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);

  await page.route('**/api/tts/voices**', async (route: Route) => {
    const upstream = await route.fetch();
    const body = await upstream.json() as Record<string, unknown>;
    await route.fulfill({
      json: {
        ...body,
        backend: 'kokoro',
        mock: false,
        available: false,
        status: 'unavailable',
        items: [],
        install_hint: KOKORO_HINT,
        mock_voices: body.mock_voices,
      },
    });
  });

  await openNarrate(page);
  await expect(page.locator('.narrate-backend-chip')).toContainText('Kokoro unavailable');
  await expect(page.getByRole('status').filter({ hasText: KOKORO_HINT })).toBeVisible();
  await page.getByRole('button', { name: 'Use mock speech preview' }).click();
  await expect(page.locator('.narrate-mock-preview')).toBeVisible();

  const postWait = page.waitForRequest(
    (item) => item.method() === 'POST' && item.url().includes('/api/tts'),
  );
  await page.getByLabel('Narration script').fill('Explicit mock override line.');
  await page.locator('.narrate-sentence-chip').first().getByRole('button', { name: 'Preview' }).click();
  const request = await postWait;
  const posted = request.postDataJSON() as { backend?: string; text: string };
  expect(posted.backend).toBe('mock');
  expect(posted.text).toBe('Explicit mock override line.');
  await page.unroute('**/api/tts/voices**');

  const probe = await page.request.post('/api/tts', {
    data: { project_id: projectId, text: 'probe', voice: 'mock-narrator', backend: 'mock' },
  });
  expect(probe.status()).toBe(201);
});

test('clone preview consent cancel posts nothing; confirm mock labels; 409 without mock override', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);

  const referenceJob = await page.request.post('/api/tts', {
    data: { project_id: projectId, text: 'Reference line for clone.', voice: 'mock-narrator' },
  });
  expect(referenceJob.status()).toBe(201);
  const referencePayload = await referenceJob.json() as { job_id: string };
  await waitForTtsJob(page.request, referencePayload.job_id, 'succeeded');
  const refAsset = await (await page.request.get(`/api/tts/jobs/${referencePayload.job_id}`)).json() as { asset_id: string };
  await page.evaluate(({ pid, aid }) => {
    window.localStorage.setItem(`openmusic-speech-assets-${pid}`, JSON.stringify([aid]));
  }, { pid: projectId, aid: refAsset.asset_id });

  await page.route('**/api/tts/voices**', async (route: Route) => {
    const upstream = await route.fetch();
    const body = await upstream.json() as Record<string, unknown>;
    await route.fulfill({
      json: { ...body, backend: 'kokoro', mock: false, available: false, status: 'unavailable', items: [], install_hint: KOKORO_HINT },
    });
  });

  await openNarrate(page);
  await page.getByRole('button', { name: 'Open clone-preview flow' }).click();
  await expect.poll(async () => {
    const options = await page.getByLabel('Reference audio asset').locator('option').count();
    return options > 1;
  }).toBe(true);
  await page.getByLabel('Reference audio asset').selectOption(refAsset.asset_id);
  const runClonePreview = page.locator('.narrate-clone-buttons').getByRole('button', { name: /Run .*clone preview/ });
  await expect(runClonePreview).toBeDisabled();
  await page.getByRole('button', { name: 'Review consent' }).click();
  await expect(page.getByText(VOCAL_CLONE_CONSENT_STATEMENT)).toBeVisible();
  await expect(runClonePreview).toBeDisabled();

  const postsBefore = await page.evaluate(() => 0);
  const clonePosts: string[] = [];
  page.on('request', (req) => {
    if (req.method() === 'POST' && req.url().includes('/api/tts/clone-preview')) clonePosts.push(req.url());
  });
  await page.locator('.vocal-consent-card').getByRole('button', { name: 'Cancel' }).click();
  expect(postsBefore).toBe(0);
  expect(clonePosts.length).toBe(0);

  await page.getByRole('button', { name: 'Close' }).click();
  await page.getByRole('button', { name: 'Use mock speech preview' }).click();
  await page.getByRole('button', { name: 'Open clone-preview flow' }).click();
  await page.getByLabel('Reference audio asset').selectOption(refAsset.asset_id);
  await page.getByRole('button', { name: 'Review consent' }).click();
  await page.getByLabel('I confirm this statement').check();
  await expect(runClonePreview).toBeEnabled();
  const confirmPost = page.waitForRequest((item) => item.method() === 'POST' && item.url().includes('/api/tts/clone-preview'));
  await page.getByRole('button', { name: 'Confirm consent' }).click();
  const confirmReq = await confirmPost;
  const body = confirmReq.postDataJSON() as { backend?: string; reference: { consent: { statement: string } } };
  expect(body.backend).toBe('mock');
  expect(body.reference.consent.statement).toBe(VOCAL_CLONE_CONSENT_STATEMENT);
  await expect(page.locator('.narrate-clone-result')).toContainText('experimental mock preview — not a real clone', { timeout: 60000 });

  if (await page.getByRole('button', { name: 'Close' }).isVisible()) {
    await page.getByRole('button', { name: 'Close' }).click();
  }

  await page.unroute('**/api/tts/voices**');
  await page.getByRole('button', { name: 'Back to Kokoro backend' }).click();
  await page.route('**/api/tts/voices**', async (route: Route) => {
    const upstream = await route.fetch();
    const body = await upstream.json() as Record<string, unknown>;
    await route.fulfill({
      json: { ...body, backend: 'kokoro', mock: false, available: true, status: 'ok', items: [{ id: 'af_heart', name: 'Heart', kind: 'preset', language: 'en-US', experimental: false, available: true }] },
    });
  });
  await page.reload();
  await page.evaluate(({ pid, aid }) => {
    window.localStorage.setItem(`openmusic-speech-assets-${pid}`, JSON.stringify([aid]));
  }, { pid: projectId, aid: refAsset.asset_id });
  await expect.poll(async () => page.locator('.narrate-library-row').count()).toBeGreaterThan(0);
  await page.getByRole('button', { name: 'Open clone-preview flow' }).click();
  await expect.poll(async () => page.getByLabel('Reference audio asset').locator('option').count()).toBeGreaterThan(1);
  await page.getByLabel('Reference audio asset').selectOption(refAsset.asset_id);
  await page.getByRole('button', { name: 'Review consent' }).click();
  await page.getByLabel('I confirm this statement').check();
  await page.getByRole('button', { name: 'Confirm consent' }).click();
  await expect(page.locator('.narrate-clone-409')).toHaveText('No voice-cloning backend is integrated in this release', { timeout: 15000 });
});

test('speech library delete calls DELETE and removes the asset', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);
  const created = await page.request.post('/api/tts', {
    data: { project_id: projectId, text: 'Clip to delete.', voice: 'mock-narrator' },
  });
  const createdPayload = await created.json() as { job_id: string };
  await waitForTtsJob(page.request, createdPayload.job_id, 'succeeded');
  const assetId = (await (await page.request.get(`/api/tts/jobs/${createdPayload.job_id}`)).json() as { asset_id: string }).asset_id;

  await page.evaluate(({ pid, aid }) => {
    window.localStorage.setItem(`openmusic-speech-assets-${pid}`, JSON.stringify([aid]));
  }, { pid: projectId, aid: assetId });
  await openNarrate(page);
  await expect(page.locator('.narrate-library-row')).toHaveCount(1);

  page.on('dialog', (dialog) => { void dialog.accept(); });
  const deleteReq = page.waitForRequest((item) => item.method() === 'DELETE' && item.url().includes(`/api/tts/${assetId}`));
  await page.locator('.narrate-library-row').getByRole('button', { name: 'Remove' }).click();
  await deleteReq;
  await expect(page.locator('.narrate-library-row')).toHaveCount(0);
  expect((await page.request.get(`/api/assets/${assetId}`)).status()).toBe(404);
});

test('speech export WAV works and MP3 disabled without FFmpeg; Article 50 note shown', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);
  await openNarrate(page);

  await page.route('**/api/system**', async (route: Route) => {
    const upstream = await route.fetch();
    const body = await upstream.json() as Record<string, unknown>;
    await route.fulfill({
      json: {
        ...body,
        ffmpeg: { found: false, path: null, version: null },
      },
    });
  });
  await page.reload();

  const created = await page.request.post('/api/tts', {
    data: { project_id: projectId, text: 'Export this narration.', voice: 'mock-narrator' },
  });
  const createdPayload = await created.json() as { job_id: string };
  await waitForTtsJob(page.request, createdPayload.job_id, 'succeeded');
  const assetId = (await (await page.request.get(`/api/tts/jobs/${createdPayload.job_id}`)).json() as { asset_id: string }).asset_id;

  await page.evaluate(({ pid, aid }) => {
    const key = `openmusic-speech-assets-${pid}`;
    window.localStorage.setItem(key, JSON.stringify([aid]));
  }, { pid: projectId, aid: assetId });
  await page.reload();

  await page.locator('.narrate-library-row').first().getByRole('button', { name: 'Export' }).click();
  const mp3 = page.getByRole('menuitem', { name: /MP3/ });
  await expect(mp3).toBeDisabled();
  const wav = page.getByRole('menuitem', { name: /WAV/ });
  await wav.click();
  await expect(page.getByText('Article 50')).toBeVisible({ timeout: 10000 });
});

test('Narration route lazy-loads from the sidebar', async ({ page }) => {
  await waitForBackend(page.request);
  await page.goto('/');
  await page.getByRole('link', { name: 'Narration' }).click();
  await expect(page).toHaveURL(/\/narrate$/);
  await expect(page.locator('.narrate-page h1')).toHaveText('Narration');
});