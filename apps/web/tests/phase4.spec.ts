import { expect, test, type APIRequestContext, type Page } from '@playwright/test';

// Vocal renders use one global active slot; run these specs serially.
test.describe.configure({ mode: 'serial' });

const CONSENT =
  'I confirm I own or have explicit permission to clone this voice, and I accept the output is an experimental mock preview, not a real clone.';
const BANNER = 'Experimental — not a full DAW.';

async function waitForBackend(request: APIRequestContext) {
  await expect.poll(async () => {
    try {
      return (await request.get('/api/health')).status();
    } catch {
      return 0;
    }
  }, { timeout: 30000 }).toBe(200);
}

async function createProject(request: APIRequestContext, name: string) {
  const response = await request.post('/api/projects', { data: { name } });
  expect(response.status()).toBe(201);
  return await response.json() as { id: string };
}

async function createSong(request: APIRequestContext, projectId: string, title: string) {
  const response = await request.post('/api/songs', {
    data: {
      project_id: projectId,
      title,
      prompt: `${title} vocal alignment bed`,
      lyrics: 'la la',
      model_id: 'ace-step-1.5',
      params: { duration_s: 4, variants: 1 },
    },
  });
  expect(response.status()).toBe(201);
  const created = await response.json() as { song: { id: string }; generation: { id: string } };
  await expect.poll(async () => {
    const generation = await request.get(`/api/generations/${created.generation.id}`);
    return (await generation.json() as { status: string }).status;
  }, { timeout: 45000 }).toBe('succeeded');
  const detail = await request.get(`/api/songs/${created.song.id}`);
  const body = await detail.json() as { assets: { id: string; kind: string }[] };
  const audioId = body.assets.find((asset) => asset.kind === 'audio')?.id ?? '';
  expect(audioId).toBeTruthy();
  return { songId: created.song.id, audioId };
}

async function openVocalLab(page: Page, projectId: string, songId: string) {
  await page.addInitScript((id) => window.localStorage.setItem('openmusic-project', id), projectId);
  await page.goto(`/vocal?song=${songId}`);
  const lab = page.locator('.vocal-lab-page');
  await expect(lab.getByText(BANNER)).toBeVisible();
  await expect(lab.getByRole('heading', { name: 'Vocal Lab' })).toBeVisible();
  await expect(lab.getByLabel('Song for vocal render')).toHaveValue(songId, { timeout: 15000 });
}

async function generateFromUi(page: Page, songId: string) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const response = page.waitForResponse(
      (item) => item.request().method() === 'POST' && item.url().includes(`/api/songs/${songId}/vocal`),
    );
    await page.getByRole('button', { name: 'Generate vocal' }).click();
    const post = await response;
    if (post.status() === 201) return await post.json() as { job_id: string };
    if (post.status() === 409) {
      await page.waitForTimeout(1000);
      continue;
    }
    expect(post.status()).toBe(201);
  }
  throw new Error('Vocal render slot stayed busy.');
}

function vlq(value: number): number[] {
  const out: number[] = [value & 0x7f];
  let rest = value >> 7;
  while (rest) {
    out.push((rest & 0x7f) | 0x80);
    rest >>= 7;
  }
  return [...out].reverse();
}

function track(events: Array<[number, number[]]>) {
  const chunks: number[] = [];
  for (const [delta, payload] of events) {
    chunks.push(...vlq(delta), ...payload);
  }
  return new Uint8Array(chunks);
}

function encodeChunk(tag: string, data: Uint8Array) {
  const tagBytes = [...tag].map((ch) => ch.charCodeAt(0));
  const len = data.length;
  return new Uint8Array([
    ...tagBytes,
    (len >> 24) & 0xff,
    (len >> 16) & 0xff,
    (len >> 8) & 0xff,
    len & 0xff,
    ...data,
  ]);
}

function smf(tracks: Uint8Array[], division = 480) {
  const header = new Uint8Array([
    0x4d, 0x54, 0x68, 0x64,
    0x00, 0x00, 0x00, 0x06,
    0x00, 0x00,
    0x00, tracks.length,
    (division >> 8) & 0xff,
    division & 0xff,
  ]);
  const parts = [header, ...tracks.map((track) => encodeChunk('MTrk', track))];
  return new Uint8Array(parts.flatMap((part) => [...part]));
}

function tinyMidi(): Buffer {
  const events: Array<[number, number[]]> = [
    [0, [0xff, 0x51, 0x03, 0x07, 0xa1, 0x20]],
    [0, [0x90, 60, 90]],
    [480, [0x80, 60, 0]],
    [0, [0xff, 0x2f, 0x00]],
  ];
  return Buffer.from(smf([track(events)]));
}

const fourBarNotes = () => [
  { start_s: 0, duration_s: 0.5, midi_pitch: 60, lyric: 'la' },
  { start_s: 0.5, duration_s: 0.5, midi_pitch: 62, lyric: 'la' },
  { start_s: 1, duration_s: 0.5, midi_pitch: 64, lyric: 'loo' },
  { start_s: 1.5, duration_s: 0.5, midi_pitch: 65, lyric: 'loo' },
];

test('lazy Library route mounts after code split', async ({ page, request }) => {
  await waitForBackend(request);
  await page.goto('/');
  await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('link', { name: /Library/ }).click();
  await expect(page.getByRole('heading', { name: /Library/i })).toBeVisible({ timeout: 15000 });
  await expect(page.locator('.library-page .library-count')).toBeVisible();
});

test('Vocal Lab shows experimental banner and mock voice labels', async ({ page, request }) => {
  await waitForBackend(request);
  const project = await createProject(request, 'P4 banner');
  const { songId } = await createSong(request, project.id, 'Banner song');
  await openVocalLab(page, project.id, songId);
  await expect(page.getByText(BANNER)).toBeVisible();
  await expect(page.getByText('mock voice · experimental').first()).toBeVisible();
});

test('four-bar lyrics generate a playable mock vocal stem', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);
  const project = await createProject(request, 'P4 generate');
  const { songId } = await createSong(request, project.id, 'Generate song');
  await openVocalLab(page, project.id, songId);
  await page.getByTestId('vocal-four-bar-starter').click();
  await generateFromUi(page, songId);
  await expect(page.locator('.vocal-clip-label')).toHaveText('mock vocal', { timeout: 60000 });
  const vocal = page.locator('audio[aria-label="Mock vocal playback"]');
  await page.getByRole('button', { name: 'Play mock vocal' }).click();
  await expect.poll(() => vocal.evaluate((node: HTMLAudioElement) => node.currentTime), { timeout: 8000 }).toBeGreaterThan(0);
  const duration = await vocal.evaluate((node: HTMLAudioElement) => node.duration);
  expect(duration).toBeGreaterThan(0.8);
  expect(duration).toBeLessThan(6);
});

test('with instrumental keeps both audio clocks aligned', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);
  const project = await createProject(request, 'P4 align');
  const { songId } = await createSong(request, project.id, 'Align song');
  await openVocalLab(page, project.id, songId);
  await page.getByTestId('vocal-four-bar-starter').click();
  await generateFromUi(page, songId);
  await expect(page.locator('.vocal-clip-label')).toHaveText('mock vocal', { timeout: 60000 });
  await page.getByLabel('Play with instrumental').check();
  await page.getByRole('button', { name: 'Play mock vocal' }).click();
  const vocal = page.locator('audio[aria-label="Mock vocal playback"]');
  const instrumental = page.locator('audio[aria-label="Instrumental alignment playback"]');
  await expect.poll(async () => {
    const v = await vocal.evaluate((node: HTMLAudioElement) => node.currentTime);
    const i = await instrumental.evaluate((node: HTMLAudioElement) => node.currentTime);
    return Math.abs(v - i) < 0.35 && v > 0.05;
  }, { timeout: 8000 }).toBe(true);
});

test('MIDI import populates the piano roll', async ({ page, request }) => {
  await waitForBackend(request);
  const project = await createProject(request, 'P4 midi');
  const { songId } = await createSong(request, project.id, 'MIDI song');
  await openVocalLab(page, project.id, songId);
  const midi = tinyMidi();
  await page.locator('input[type="file"][accept]').setInputFiles({
    name: 'phase4.mid',
    mimeType: 'audio/midi',
    buffer: midi,
  });
  await expect(page.locator('.vocal-note')).toHaveCount(1, { timeout: 10000 });
});

test('piano roll edits appear in the vocal render payload', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);
  const project = await createProject(request, 'P4 roll');
  const { songId } = await createSong(request, project.id, 'Roll song');
  await openVocalLab(page, project.id, songId);
  await page.getByTestId('vocal-four-bar-starter').click();
  const vocalRequest = page.waitForRequest((req) => req.method() === 'POST' && req.url().includes(`/api/songs/${songId}/vocal`));
  const job = await generateFromUi(page, songId);
  const payload = (await vocalRequest).postDataJSON() as { notes: { midi_pitch: number; duration_s: number }[]; per_note?: unknown[] };
  await expect.poll(async () => {
    const row = await request.get(`/api/vocal/jobs/${job.job_id}`);
    return (await row.json() as { status: string }).status;
  }, { timeout: 60000 }).toBe('succeeded');
  expect(payload.notes.length).toBe(4);
  expect(payload.notes[0]?.midi_pitch).toBe(60);
  await page.locator('.vocal-note').first().click();
  await page.keyboard.press('Delete');
  await expect(page.locator('.vocal-note')).toHaveCount(3);
  const secondRequest = page.waitForRequest((req) => req.method() === 'POST' && req.url().includes(`/api/songs/${songId}/vocal`));
  await page.getByRole('button', { name: 'Generate vocal' }).click();
  const secondPayload = (await secondRequest).postDataJSON() as { notes: unknown[] };
  expect(secondPayload.notes).toHaveLength(3);
});

test('clone without consent returns 403 with the exact statement', async ({ request }) => {
  await waitForBackend(request);
  const project = await createProject(request, 'P4 consent deny');
  const { songId, audioId } = await createSong(request, project.id, 'Consent deny');
  const response = await request.post(`/api/songs/${songId}/vocal`, {
    data: {
      notes: fourBarNotes(),
      voice: 'mock-alto',
      reference: { asset_id: audioId, consent: { confirmed: false, statement: '' } },
    },
  });
  expect(response.status()).toBe(403);
  const body = await response.json() as { error: { message: string } };
  expect(body.error.message).toContain(CONSENT);
});

test('confirmed consent produces a mock clone preview label', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);
  const project = await createProject(request, 'P4 consent ok');
  const { songId, audioId } = await createSong(request, project.id, 'Consent ok');
  await openVocalLab(page, project.id, songId);
  await page.getByTestId('vocal-four-bar-starter').click();
  await page.getByLabel('Reference audio for experimental mock clone').selectOption(audioId);
  await expect(page.getByRole('dialog')).toBeVisible();
  await page.getByRole('checkbox', { name: /confirm this exact statement/i }).check();
  await page.getByRole('button', { name: 'Confirm consent' }).click();
  await expect(page.getByText('experimental mock preview — not a real clone').first()).toBeVisible();
  await generateFromUi(page, songId);
  await expect(page.getByText('experimental mock preview — not a real clone').first()).toBeVisible({ timeout: 60000 });
});

test('export stem starts download workflow with sidecar note', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);
  const project = await createProject(request, 'P4 export');
  const { songId } = await createSong(request, project.id, 'Export vocal');
  await openVocalLab(page, project.id, songId);
  await page.getByTestId('vocal-four-bar-starter').click();
  await generateFromUi(page, songId);
  await expect(page.locator('.vocal-clip-label')).toHaveText('mock vocal', { timeout: 60000 });
  const exportPromise = page.waitForResponse((response) => response.request().method() === 'POST' && response.url().includes('/api/exports'));
  const downloadPromise = page.waitForEvent('download');
  await page.getByRole('button', { name: 'Export stem' }).click();
  expect((await exportPromise).status()).toBe(200);
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toMatch(/\.wav$/i);
  await expect(page.getByText(/provenance sidecar/i)).toBeVisible();
});

test('switching songs resets alignment and still generates', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);
  const project = await createProject(request, 'P4 switch');
  const first = await createSong(request, project.id, 'Song A');
  const second = await createSong(request, project.id, 'Song B');
  await openVocalLab(page, project.id, first.songId);
  await page.getByTestId('vocal-four-bar-starter').click();
  await page.getByLabel('Song for vocal render').selectOption(second.songId);
  await expect(page.getByLabel('Instrumental asset for aligned playback')).toHaveValue(second.audioId);
  await generateFromUi(page, second.songId);
  await expect(page.locator('.vocal-clip-label')).toHaveText('mock vocal', { timeout: 60000 });
});

test('reload rehydrates the latest mock vocal clip', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);
  const project = await createProject(request, 'P4 rehydrate');
  const { songId } = await createSong(request, project.id, 'Reload vocal');
  await openVocalLab(page, project.id, songId);
  await page.getByTestId('vocal-four-bar-starter').click();
  await generateFromUi(page, songId);
  await expect(page.locator('.vocal-clip-label')).toHaveText('mock vocal', { timeout: 60000 });
  await page.reload();
  await expect(page.getByLabel('Song for vocal render')).toHaveValue(songId, { timeout: 15000 });
  await expect(page.locator('.vocal-clip-label')).toHaveText('mock vocal', { timeout: 15000 });
  await expect(page.getByRole('button', { name: 'Play mock vocal' })).toBeEnabled();
});

test('per-note override tracks the selected note after delete', async ({ page, request }) => {
  test.setTimeout(180000);
  await waitForBackend(request);
  const project = await createProject(request, 'P4 per-note');
  const { songId } = await createSong(request, project.id, 'Per note');
  await openVocalLab(page, project.id, songId);
  await page.getByTestId('vocal-four-bar-starter').click();
  const second = page.locator('.vocal-note').nth(1);
  await second.click();
  await page.getByLabel('Vibrato amount').fill('0.55');
  await page.locator('.vocal-note').first().click();
  await page.keyboard.press('Delete');
  await expect(page.locator('.vocal-note')).toHaveCount(3);
  const vocalRequest = page.waitForRequest((req) => req.method() === 'POST' && req.url().includes(`/api/songs/${songId}/vocal`));
  await page.getByRole('button', { name: 'Generate vocal' }).click();
  const payload = (await vocalRequest).postDataJSON() as {
    per_note?: { index: number; vibrato?: number }[];
    notes: { midi_pitch: number }[];
  };
  expect(payload.per_note?.length).toBe(1);
  expect(payload.per_note?.[0]?.vibrato).toBeCloseTo(0.55, 2);
  expect(payload.notes[payload.per_note?.[0]?.index ?? -1]?.midi_pitch).toBe(62);
});