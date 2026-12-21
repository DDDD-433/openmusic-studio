import { expect, test, type APIRequestContext, type Page, type Request } from '@playwright/test';

interface ApiGeneration {
  id: string;
  version: number;
  status: string;
  label?: string | null;
  favorite?: boolean;
  input_json?: string;
}

interface ApiAsset {
  id: string;
  kind: string;
  generation_id?: string;
  duration_s?: number;
  metadata?: Record<string, unknown>;
}

interface ApiSongDetail {
  id: string;
  title: string;
  lyrics?: string | null;
  versions: ApiGeneration[];
  assets: ApiAsset[];
}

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

async function getSongDetail(request: APIRequestContext, songId: string): Promise<ApiSongDetail> {
  const response = await request.get(`/api/songs/${songId}`);
  expect(response.status()).toBe(200);
  return await response.json() as ApiSongDetail;
}

async function createProject(page: Page, name: string) {
  const created = page.waitForResponse((response) => response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/projects');
  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill(name);
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  const project = await (await created).json() as { id: string };
  await expect(page.getByLabel('Current project')).toHaveValue(project.id);
}

async function waitVersionSucceeded(request: APIRequestContext, songId: string, version: number): Promise<ApiSongDetail> {
  await expect.poll(async () => {
    const detail = await getSongDetail(request, songId);
    return detail.versions.find((item) => item.version === version)?.status ?? 'missing';
  }, { timeout: 30000 }).toBe('succeeded');
  return getSongDetail(request, songId);
}

async function createSongViaApi(request: APIRequestContext, projectId: string, title: string, variants = 1): Promise<{ songId: string; assets: ApiAsset[] }> {
  const response = await request.post('/api/songs', {
    data: {
      project_id: projectId,
      title,
      prompt: `${title} — a warm local generation`,
      model_id: 'ace-step-1.5',
      params: { duration_s: 30, variants },
    },
  });
  expect(response.status()).toBe(201);
  const { song } = await response.json() as { song: { id: string } };
  const detail = await waitVersionSucceeded(request, song.id, 1);
  return { songId: song.id, assets: detail.assets.filter((asset) => asset.kind === 'audio') };
}

async function createVersionViaApi(request: APIRequestContext, songId: string): Promise<ApiGeneration> {
  const response = await request.post(`/api/songs/${songId}/versions`, { data: {} });
  expect(response.status()).toBe(201);
  const generation = await response.json() as ApiGeneration;
  await waitVersionSucceeded(request, songId, generation.version);
  return generation;
}

async function generateSongViaUi(page: Page, prompt: string): Promise<string> {
  await page.getByLabel('Describe your song').fill(prompt);
  await page.getByRole('button', { name: /Generate song/ }).click();
  await expect(page).toHaveURL(/\/songs\//, { timeout: 30000 });
  const songId = new URL(page.url()).pathname.split('/').pop() ?? '';
  expect(songId).toBeTruthy();
  return songId;
}

function assetSrcRegex(assetId: string): RegExp {
  return new RegExp(`/api/assets/${assetId}/file$`);
}

test('variants default to two takes, take switching moves the player, and export honors the active take', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'P2 takes and export');

  await page.getByRole('button', { name: /Advanced settings/ }).click();
  await expect(page.getByRole('button', { name: 'Decrease variants' })).toBeVisible();
  await expect(page.locator('.variant-control .stepper strong')).toHaveText('2');

  await page.getByLabel('Describe your song').fill('bright piano figure over soft drums');
  const songPost = page.waitForRequest(isSongPost);
  await page.getByRole('button', { name: /Generate song/ }).click();
  const body = (await songPost).postDataJSON() as { params?: { variants?: number } };
  expect(body.params?.variants).toBe(2);
  await expect(page).toHaveURL(/\/songs\//, { timeout: 30000 });
  const songId = new URL(page.url()).pathname.split('/').pop() ?? '';
  expect(songId).toBeTruthy();
  await expect(page.locator('.takes-row')).toBeVisible({ timeout: 30000 });
  const takeChips = page.locator('.take-chip');
  await expect(takeChips).toHaveCount(2);
  await expect(page.getByRole('button', { name: '✦ Variation', exact: true })).toBeVisible();

  const detail = await getSongDetail(request, songId);
  const first = detail.versions.find((item) => item.version === 1);
  expect(first).toBeTruthy();
  const takes = detail.assets
    .filter((asset) => asset.kind === 'audio' && asset.generation_id === first?.id)
    .sort((a, b) => Number(a.metadata?.variant ?? 0) - Number(b.metadata?.variant ?? 0));
  expect(takes).toHaveLength(2);

  const audio = page.locator('audio');
  await expect(audio).toHaveAttribute('src', assetSrcRegex(takes[0]?.id ?? ''));

  await takeChips.nth(1).click();
  await expect(audio).toHaveAttribute('src', assetSrcRegex(takes[1]?.id ?? ''));
  await expect(takeChips.nth(1)).toHaveAttribute('aria-pressed', 'true');
  await expect(takeChips.nth(0)).toHaveAttribute('aria-pressed', 'false');

  await page.getByRole('button', { name: '↧ Export', exact: true }).click();
  const exportFile = page.waitForResponse((response) => response.url().includes('/api/exports/') && response.url().endsWith('/file'));
  const downloadPromise = page.waitForEvent('download');
  await page.getByRole('menuitem', { name: /WAV/ }).click();
  expect((await exportFile).ok()).toBe(true);
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toMatch(/-v1-take2\.wav$/);
});

test('repaint requires a waveform selection and explains why it is disabled', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'P2 repaint gate');
  const songId = await generateSongViaUi(page, 'steady arpeggio for testing the repaint gate');
  await expect(page.locator('.takes-row')).toBeVisible({ timeout: 30000 });

  const repaintButton = page.getByRole('button', { name: /Repaint selection/ });
  await expect(repaintButton).toBeDisabled();
  await expect(repaintButton).toHaveAttribute('title', 'Select a region on the waveform first.');
  await expect(page.getByText('Select a region on the waveform first.')).toBeVisible();
  expect((await getSongDetail(request, songId)).versions).toHaveLength(1);
});

test('repainting a selected region creates a new playable version', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'P2 repaint flow');
  const songId = await generateSongViaUi(page, 'warm analog chords that deserve a repaint');
  await expect(page.locator('.takes-row')).toBeVisible({ timeout: 30000 });

  const repaintButton = page.getByRole('button', { name: /Repaint selection/ });
  const waveform = page.locator('.waveform');
  const box = await waveform.boundingBox();
  expect(box).toBeTruthy();
  const startY = box!.y + box!.height / 2;
  await page.mouse.move(box!.x + box!.width * 0.25, startY);
  await page.mouse.down();
  await page.mouse.move(box!.x + box!.width * 0.6, startY, { steps: 6 });
  await page.mouse.up();

  await expect(page.locator('.waveform-region-row')).toContainText(/Selection · 0:0\d – 0:1\d/);
  await expect(repaintButton).toBeEnabled();

  const repaintRequest = page.waitForRequest((req) => req.method() === 'POST' && new URL(req.url()).pathname.endsWith('/repaint'));
  await repaintButton.click();
  const posted = await repaintRequest;
  const body = posted.postDataJSON() as { start_s?: number; end_s?: number; source_asset_id?: string };
  expect(body.start_s).toBeGreaterThanOrEqual(0);
  expect(body.end_s!).toBeGreaterThan(body.start_s!);
  expect(body.source_asset_id).toBeTruthy();

  await expect(page.locator('.generation-card')).toBeVisible();
  await expect(page.getByRole('tab', { name: /Version 2/ })).toBeVisible({ timeout: 30000 });

  const after = await waitVersionSucceeded(request, songId, 2);
  const repainted = after.versions.find((item) => item.version === 2);
  expect(repainted?.input_json).toContain('"task":"repaint"');
  const repaintedAsset = after.assets.find((asset) => asset.generation_id === repainted?.id);
  expect(repaintedAsset).toBeTruthy();
  await expect(page.locator('audio')).toHaveAttribute('src', assetSrcRegex(repaintedAsset?.id ?? ''), { timeout: 15000 });

  const audio = page.locator('audio');
  await page.getByRole('button', { name: /Play song|Pause song/ }).click();
  if (await audio.evaluate((node: HTMLAudioElement) => node.paused)) {
    await page.getByRole('button', { name: /Play song/ }).click();
  }
  await expect.poll(() => audio.evaluate((node: HTMLAudioElement) => node.currentTime), { timeout: 5000 }).toBeGreaterThan(0);
});

test('extend adds the requested seconds as a longer new version', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'P2 extend');
  const songId = await generateSongViaUi(page, 'short loop that should grow into a full song');
  await expect(page.locator('.takes-row')).toBeVisible({ timeout: 30000 });

  const extendButton = page.getByRole('button', { name: '↗ Extend', exact: true });
  await expect(extendButton).toBeEnabled();
  await extendButton.click();

  const popover = page.locator('.extend-popover');
  await expect(popover).toBeVisible();
  await expect(popover.getByText('30s')).toBeVisible();
  await expect(page.locator('.meta-chip', { hasText: 'DURATION' }).locator('strong')).toHaveText('0:30');

  const extendRequest = page.waitForRequest((req) => req.method() === 'POST' && new URL(req.url()).pathname.endsWith('/extend'));
  await popover.getByRole('button', { name: /Extend ↗/ }).click();
  const posted = await extendRequest;
  const body = posted.postDataJSON() as { extra_s?: number };
  expect(body.extra_s).toBe(30);

  await expect(page.getByRole('tab', { name: /Version 2/ })).toBeVisible({ timeout: 30000 });
  const after = await waitVersionSucceeded(request, songId, 2);
  const extended = after.versions.find((item) => item.version === 2);
  expect(extended?.input_json).toContain('"task":"extend"');
  const extendedAsset = after.assets.find((asset) => asset.generation_id === extended?.id);
  expect(extendedAsset?.duration_s).toBeGreaterThanOrEqual(60);
  await expect(page.locator('.meta-chip', { hasText: 'DURATION' }).locator('strong')).toHaveText('1:00', { timeout: 15000 });
});

test('extend is disabled with the honest message when the backend lacks the capability', async ({ page, request }) => {
  await waitForBackend(request);
  const projectResponse = await request.post('/api/projects', { data: { name: 'P2 extend unsupported' } });
  expect(projectResponse.status()).toBe(201);
  const project = await projectResponse.json() as { id: string };
  const { songId } = await createSongViaApi(request, project.id, 'song on a base model without extend');

  await page.route('**/api/health', (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({
      status: 'ok',
      version: '1.0.0',
      backends: {
        music: 'acestep',
        music_available: true,
        music_url: 'http://127.0.0.1:8001',
        music_capabilities: { repaint: true, cover: true, extend: false, max_variants: 8 },
      },
    }),
  }));
  await page.goto(`/songs/${songId}`);

  const extendButton = page.getByRole('button', { name: '↗ Extend', exact: true });
  await expect(extendButton).toBeVisible({ timeout: 15000 });
  await expect(extendButton).toBeDisabled();
  await expect(extendButton).toHaveAttribute('title', "This model doesn't support extend. Try the base model or a new generation.");
  await expect(page.getByText("This model doesn't support extend. Try the base model or a new generation.")).toBeVisible();
});

test('cover creates a new version from another song in the project', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'P2 cover');
  const projectId = await page.getByLabel('Current project').inputValue();
  const reference = await createSongViaApi(request, projectId, 'reference track with steady groove', 1);
  expect(reference.assets).toHaveLength(1);

  const songId = await generateSongViaUi(page, 'lo-fi beat for late night coding');
  await expect(page.locator('.takes-row')).toBeVisible({ timeout: 30000 });

  await page.getByRole('button', { name: '◑ Cover', exact: true }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole('radio')).toHaveCount(1);
  await expect(dialog).toContainText('reference track with steady groove');
  await expect(dialog).toContainText('0:30');

  const coverRequest = page.waitForRequest((req) => req.method() === 'POST' && new URL(req.url()).pathname.endsWith('/cover'));
  await dialog.getByRole('button', { name: /Create cover version/ }).click();
  const posted = await coverRequest;
  const body = posted.postDataJSON() as { reference_asset_id?: string; cover_strength?: number };
  expect(body.reference_asset_id).toBe(reference.assets[0]?.id);
  expect(body.cover_strength).toBe(1);

  await expect(page.getByRole('tab', { name: /Version 2/ })).toBeVisible({ timeout: 30000 });
  const after = await waitVersionSucceeded(request, songId, 2);
  const coverVersion = after.versions.find((item) => item.version === 2);
  expect(coverVersion?.input_json).toContain('"task":"cover"');
  await expect(page.locator('.audio-ready')).toContainText('succeeded', { timeout: 15000 });
});

test('rename, favorite, and delete manage versions and survive reloads', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'P2 version management');
  const songId = await generateSongViaUi(page, 'a song with versions to manage');
  await expect(page.locator('.takes-row')).toBeVisible({ timeout: 30000 });
  await createVersionViaApi(request, songId);

  await page.reload();
  await expect(page.getByRole('tab', { name: /Version 2/ })).toBeVisible({ timeout: 15000 });
  await expect(page.getByRole('tab', { name: /Version 2/ })).toHaveAttribute('aria-selected', 'true');

  await page.getByRole('button', { name: '✎ Rename' }).click();
  await page.getByLabel('Version label').fill('Chorus take');
  await page.getByRole('button', { name: /Save label/ }).click();
  const namedTab = page.getByRole('tab', { name: /Version 2 · Chorus take/ });
  await expect(namedTab).toBeVisible();

  await page.getByRole('button', { name: '☆ Favorite' }).click();
  await expect(namedTab).toContainText('★');
  await expect(page.getByRole('button', { name: '★ Favorite' })).toHaveAttribute('aria-pressed', 'true');

  await page.reload();
  await expect(namedTab).toBeVisible({ timeout: 15000 });
  await expect(namedTab).toContainText('★');
  await expect(page.getByRole('button', { name: '★ Favorite' })).toHaveAttribute('aria-pressed', 'true');

  await page.getByRole('button', { name: '✕ Delete' }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog).toContainText('Delete Version 2?');
  await expect(dialog).toContainText("can't be undone");
  await dialog.getByRole('button', { name: /Delete version/ }).click();

  await expect(page.getByRole('tab', { name: /Version 2/ })).toHaveCount(0);
  await expect(page.getByRole('tab', { name: /Version 1/ })).toHaveAttribute('aria-selected', 'true');

  const remaining = await getSongDetail(request, songId);
  expect(remaining.versions.map((item) => item.version)).toEqual([1]);
  const firstAsset = remaining.assets.find((asset) => asset.kind === 'audio' && asset.generation_id === remaining.versions[0]?.id);
  await expect(page.locator('audio')).toHaveAttribute('src', assetSrcRegex(firstAsset?.id ?? ''), { timeout: 15000 });
});

test('the lyrics editor saves song lyrics and the regenerate button is an honest stub', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'P2 lyrics editor');
  const songId = await generateSongViaUi(page, 'quiet instrumental that will gain words');
  await expect(page.locator('.takes-row')).toBeVisible({ timeout: 30000 });

  await page.getByRole('button', { name: /Regenerate lyrics/ }).click();
  await expect(page.getByText("Lyrics generation isn't available yet — it's planned for a later phase.")).toBeVisible();

  await page.getByRole('button', { name: /Edit lyrics/ }).click();
  const editor = page.getByLabel('Song lyrics');
  await expect(page.locator('.lyrics-editor-note')).toContainText('Edits apply to future generations of this song.');
  await editor.fill('[Verse]\nRain on the studio window');
  await page.getByRole('button', { name: /Save lyrics/ }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Lyrics saved' })).toBeVisible();

  await page.reload();
  await expect(page.locator('.lyrics-view')).toContainText('Rain on the studio window');
  await expect(page.locator('.lyric-tag')).toHaveText('[Verse]');
  const saved = await getSongDetail(request, songId);
  expect(saved.lyrics).toContain('Rain on the studio window');
});

test('pressing a version number key switches version tabs', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await createProject(page, 'P2 keyboard shortcuts');
  const songId = await generateSongViaUi(page, 'a two version song for keyboard switching');
  await expect(page.locator('.takes-row')).toBeVisible({ timeout: 30000 });
  const second = await createVersionViaApi(request, songId);

  await page.reload();
  const firstTab = page.getByRole('tab', { name: 'Version 1', exact: true });
  const secondTab = page.getByRole('tab', { name: `Version ${second.version}`, exact: true });
  await expect(secondTab).toBeVisible({ timeout: 15000 });
  await expect(secondTab).toHaveAttribute('aria-selected', 'true');

  await page.keyboard.press('1');
  await expect(firstTab).toHaveAttribute('aria-selected', 'true');
  const detail = await getSongDetail(request, songId);
  const firstAsset = detail.assets.find((asset) => asset.kind === 'audio' && asset.generation_id === detail.versions[0]?.id);
  await expect(page.locator('audio')).toHaveAttribute('src', assetSrcRegex(firstAsset?.id ?? ''));

  await page.keyboard.press('2');
  await expect(secondTab).toHaveAttribute('aria-selected', 'true');
  const secondAsset = detail.assets.find((asset) => asset.kind === 'audio' && asset.generation_id === second.id);
  await expect(page.locator('audio')).toHaveAttribute('src', assetSrcRegex(secondAsset?.id ?? ''));

  await page.getByRole('button', { name: '✎ Rename' }).click();
  await page.getByLabel('Version label').press('2');
  await expect(page.getByLabel('Version label')).toHaveValue('2');
  await expect(secondTab).toHaveAttribute('aria-selected', 'true');
  await page.getByRole('button', { name: 'Cancel', exact: true }).click();
});
