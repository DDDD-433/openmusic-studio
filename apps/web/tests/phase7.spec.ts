import { expect, test, type APIRequestContext, type Page, type Route } from '@playwright/test';
import { FFMPEG_MISSING_MESSAGE } from '../src/features/video/constants';

test.describe.configure({ mode: 'serial', timeout: 120_000 });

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
  const created = await page.request.post('/api/projects', { data: { name: `Video QA ${Date.now()}` } });
  expect(created.status()).toBe(201);
  const project = await created.json() as { id: string };
  await page.evaluate((id) => window.localStorage.setItem('openmusic-project', id), project.id);
  return project.id;
}

async function openVideo(page: Page) {
  await page.goto('/video');
  await expect(page.locator('.video-page h1')).toHaveText('Video composer', { timeout: 15000 });
  await expect(page.locator('.video-page')).toHaveAttribute('data-system-ready', 'true', { timeout: 15000 });
}

async function waitForVideoUploadReady(page: Page) {
  await expect(page.getByRole('button', { name: 'Upload files' })).toBeEnabled({ timeout: 15000 });
}

async function tinyPngFile(page: Page): Promise<{ name: string; mimeType: string; buffer: Buffer }> {
  const dataUrl = await page.evaluate(() => {
    const canvas = document.createElement('canvas');
    canvas.width = 8;
    canvas.height = 8;
    const ctx = canvas.getContext('2d');
    if (ctx) {
      ctx.fillStyle = '#335577';
      ctx.fillRect(0, 0, 8, 8);
    }
    return canvas.toDataURL('image/png');
  });
  const base64 = dataUrl.split(',')[1] ?? '';
  return { name: 'qa-tiny.png', mimeType: 'image/png', buffer: Buffer.from(base64, 'base64') };
}

async function seedMusic(request: APIRequestContext, projectId: string): Promise<{ assetId: string; duration: number }> {
  const models = await request.get('/api/models');
  const list = await models.json() as { items: { id: string }[] };
  const modelId = list.items[0]?.id ?? 'ace-step-1.5';
  const song = await request.post('/api/songs', {
    data: {
      project_id: projectId,
      title: 'Video bed',
      prompt: 'Ambient bed',
      lyrics: null,
      instrumental: true,
      model_id: modelId,
      params: { duration_s: 6, variants: 1, thinking: false },
    },
  });
  expect(song.status()).toBe(201);
  const songBody = await song.json() as { song: { id: string }; generation: { id: string } };
  await expect.poll(async () => {
    const probe = await request.get(`/api/generations/${songBody.generation.id}`);
    return (await probe.json() as { status: string }).status;
  }, { timeout: 90000 }).toBe('succeeded');
  const detail = await request.get(`/api/songs/${songBody.song.id}`);
  const parsed = await detail.json() as { assets: { id: string; kind: string; duration_s: number }[] };
  const audio = parsed.assets.find((item) => item.kind === 'audio');
  expect(audio).toBeTruthy();
  return { assetId: audio!.id, duration: audio!.duration_s };
}

test('upload shows tiny PNG and client rejects oversized files', async ({ page }) => {
  await waitForBackend(page.request);
  await ensureProject(page);
  await openVideo(page);

  const upload = await page.locator('.video-upload-input');
  const tiny = await tinyPngFile(page);
  tiny.name = `qa-tiny-${Date.now()}.png`;
  await waitForVideoUploadReady(page);
  await upload.setInputFiles(tiny);
  await expect(page.locator('.video-inline-note')).toContainText(/uploaded\./i, { timeout: 15000 });
  await expect(page.locator('.video-media-row').filter({ hasText: tiny.name })).toBeVisible();

  const huge = { name: 'huge.png', mimeType: 'image/png', buffer: Buffer.alloc(21 * 1024 * 1024, 1) };
  await upload.setInputFiles(huge);
  await expect(page.locator('.video-inline-note')).toContainText(/over 20 MiB/i);
});

test('composer blocks without visual and enforces one visual mode', async ({ page }) => {
  await waitForBackend(page.request);
  await ensureProject(page);
  await openVideo(page);

  await expect(page.getByRole('button', { name: 'Render video' })).toBeDisabled();
  await expect(page.getByText(/Pick at least one image/i)).toBeVisible();

  const tiny = await tinyPngFile(page);
  await waitForVideoUploadReady(page);
  await page.locator('.video-upload-input').setInputFiles(tiny);
  await expect.poll(() => page.locator('.video-pick-list input[type="checkbox"]').count()).toBeGreaterThan(0);
  await page.locator('.video-pick-list input[type="checkbox"]').first().check();
  await expect(page.getByRole('button', { name: 'Render video' })).toBeEnabled();

  await page.getByRole('radio', { name: /One footage clip/i }).check();
  await expect(page.locator('.video-pick-list input[type="checkbox"]:checked')).toHaveCount(0);
  await expect(page.getByText(/Pick one footage clip/i)).toBeVisible();
});

test('render sends ducking and loudness flags and finishes with player', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);
  await openVideo(page);

  const tiny = await tinyPngFile(page);
  await waitForVideoUploadReady(page);
  await page.locator('.video-upload-input').setInputFiles(tiny);
  await expect.poll(() => page.locator('.video-pick-list input[type="checkbox"]').count()).toBeGreaterThan(0);
  await page.locator('.video-pick-list input[type="checkbox"]').first().check();

  const tts = await page.request.post('/api/tts', {
    data: { text: 'Video narration clip.', voice: 'mock-narrator', project_id: projectId, backend: 'mock' },
  });
  const ttsBody = await tts.json() as { job_id: string };
  await expect.poll(async () => (await (await page.request.get(`/api/tts/jobs/${ttsBody.job_id}`)).json() as { status: string }).status, { timeout: 45000 }).toBe('succeeded');
  const speechJob = await (await page.request.get(`/api/tts/jobs/${ttsBody.job_id}`)).json() as { asset_id: string };
  await page.evaluate(({ pid, aid }) => {
    const key = `openmusic-speech-assets-${pid}`;
    const raw = window.localStorage.getItem(key);
    const ids = raw ? JSON.parse(raw) as string[] : [];
    if (!ids.includes(aid)) window.localStorage.setItem(key, JSON.stringify([aid, ...ids]));
  }, { pid: projectId, aid: speechJob.asset_id });

  const music = await seedMusic(page.request, projectId);
  await page.reload();
  await expect(page.locator('.video-page h1')).toHaveText('Video composer');
  await expect(page.locator('.video-page')).toHaveAttribute('data-system-ready', 'true', { timeout: 15000 });
  await page.locator('.video-pick-list input[type="checkbox"]').first().check();

  await page.locator('.video-lane', { hasText: 'Narration' }).locator('input[type="checkbox"]').first().check();
  await page.locator(`input[data-asset-id="${music.assetId}"]`).check();

  await page.getByLabel('Duck music under narration + SFX').check();
  await page.getByLabel('Normalize loudness on the final mix').uncheck();

  const post = page.waitForRequest((req) => req.method() === 'POST' && req.url().includes('/api/video'));
  await page.getByRole('button', { name: 'Render video' }).click();
  const request = await post;
  const payload = request.postDataJSON() as { duck_music: boolean; normalize_loudness: boolean; narration_asset_ids: string[]; music_asset_ids: string[] };
  expect(payload.duck_music).toBe(true);
  expect(payload.normalize_loudness).toBe(false);
  expect(payload.narration_asset_ids.length).toBeGreaterThan(0);
  expect(payload.music_asset_ids).toContain(music.assetId);

  await expect(page.locator('.video-progress-card')).toBeVisible({ timeout: 15000 });
  await expect(page.locator('.video-result-player')).toBeVisible({ timeout: 90000 });
  await expect(page.getByText(/provenance sidecar/i)).toBeVisible();
  await expect(page.getByText(/Article 50/i)).toBeVisible();

  const downloadButton = page.getByRole('button', { name: 'Download MP4' }).first();
  await expect(downloadButton).toBeEnabled();
});

test('FFmpeg-missing route shows banner and disables actions', async ({ page }) => {
  await waitForBackend(page.request);

  await page.route('**/api/system', async (route: Route) => {
    await route.fulfill({
      json: {
        platform: 'win32',
        ffmpeg: { found: false, path: null },
        video: { available: false, hint: FFMPEG_MISSING_MESSAGE },
      },
    });
  });

  await ensureProject(page);
  await openVideo(page);
  await expect(page.getByRole('alert').filter({ hasText: FFMPEG_MISSING_MESSAGE })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Upload files' })).toBeDisabled();
  await expect(page.getByRole('button', { name: 'Render video' })).toBeDisabled();
});

test('timeline estimate uses measured lane durations', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);
  await openVideo(page);

  const tiny = await tinyPngFile(page);
  await waitForVideoUploadReady(page);
  await page.locator('.video-upload-input').setInputFiles(tiny);
  await page.locator('.video-pick-list input[type="checkbox"]').first().check();

  const tts = await page.request.post('/api/tts', {
    data: { text: 'Measured narration.', voice: 'mock-narrator', project_id: projectId, backend: 'mock' },
  });
  const { job_id } = await tts.json() as { job_id: string };
  await expect.poll(async () => (await (await page.request.get(`/api/tts/jobs/${job_id}`)).json() as { status: string }).status, { timeout: 45000 }).toBe('succeeded');
  const speech = await (await page.request.get(`/api/tts/jobs/${job_id}`)).json() as { asset_id: string };
  const speechAsset = await (await page.request.get(`/api/assets/${speech.asset_id}`)).json() as { duration_s: number };
  await page.evaluate(({ pid, aid }) => {
    const key = `openmusic-speech-assets-${pid}`;
    window.localStorage.setItem(key, JSON.stringify([aid]));
  }, { pid: projectId, aid: speech.asset_id });

  const music = await seedMusic(page.request, projectId);
  await page.reload();
  await expect(page.locator('.video-page h1')).toHaveText('Video composer');
  await expect(page.locator('.video-page')).toHaveAttribute('data-system-ready', 'true', { timeout: 15000 });

  await page.locator('.video-lane', { hasText: 'Narration' }).getByRole('checkbox').first().check();
  await page.locator(`input[data-asset-id="${music.assetId}"]`).check();

  const narrationDur = speechAsset.duration_s;
  const musicDur = music.duration;
  const expected = Math.max(narrationDur, musicDur);
  const minutes = Math.floor(expected / 60);
  const seconds = String(Math.floor(expected % 60)).padStart(2, '0');
  await expect(page.locator('.video-timeline-estimate')).toContainText(`${minutes}:${seconds}`);
  await expect(page.locator('.video-timeline-estimate')).toContainText('Estimated audio timeline');
});

test('renders library delete with confirm removes item', async ({ page }) => {
  await waitForBackend(page.request);
  const projectId = await ensureProject(page);

  const fakeId = `vid-test-${Date.now()}`;
  await page.evaluate(({ pid, aid }) => {
    window.localStorage.setItem(`openmusic-video-renders-${pid}`, JSON.stringify([aid]));
  }, { pid: projectId, aid: fakeId });

  await page.route(`**/api/assets/${fakeId}`, async (route: Route) => {
    await route.fulfill({
      json: {
        id: fakeId,
        kind: 'video',
        duration_s: 3.5,
        metadata: { title: 'QA render' },
      },
    });
  });

  await openVideo(page);
  await expect(page.locator('.video-library-row')).toHaveCount(1);

  page.once('dialog', (dialog) => { void dialog.accept(); });
  await page.locator('.video-library-row').getByRole('button', { name: 'Delete' }).click();
  await expect(page.locator('.video-library-row')).toHaveCount(0);
});

test('upload surfaces server 422 message containing image without size-limit overwrite', async ({ page }) => {
  await waitForBackend(page.request);
  await ensureProject(page);
  await openVideo(page);

  await waitForVideoUploadReady(page);
  await page.locator('.video-upload-input').setInputFiles({
    name: 'not-really.png',
    mimeType: 'image/png',
    buffer: Buffer.from('not a valid png'),
  });
  await expect(page.locator('.video-inline-note')).toContainText(/valid image\/png/i, { timeout: 15000 });
  await expect(page.locator('.video-inline-note')).not.toContainText(/20 MiB or smaller/i);
});