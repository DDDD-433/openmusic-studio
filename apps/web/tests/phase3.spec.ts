import { expect, test, type APIRequestContext, type Page, type Request, type Route } from '@playwright/test';

const FFMPEG_SPEC_MESSAGE = "FFmpeg isn't installed. Export to WAV still works; MP3 and stems need FFmpeg.";

async function waitForBackend(request: APIRequestContext) {
  await expect.poll(async () => {
    try {
      return (await request.get('/api/health')).status();
    } catch {
      return 0;
    }
  }, { timeout: 30000 }).toBe(200);
}

async function createProjectViaApi(request: APIRequestContext, name: string): Promise<{ id: string; name: string }> {
  const response = await request.post('/api/projects', { data: { name } });
  expect(response.status()).toBe(201);
  return await response.json() as { id: string; name: string };
}

async function createProjectViaUi(page: Page, name: string) {
  const created = page.waitForResponse((response) => response.request().method() === 'POST' && new URL(response.url()).pathname === '/api/projects');
  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill(name);
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  const body = await (await created).json() as { id: string };
  await expect(page.getByLabel('Current project')).toHaveValue(body.id);
}

function isPost(request: Request, path: string): boolean {
  return request.method() === 'POST' && new URL(request.url()).pathname === path;
}

async function expectDownload(page: Page, trigger: () => Promise<void>, pattern: RegExp) {
  const downloadPromise = page.waitForEvent('download');
  await trigger();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toMatch(pattern);
}

const MOCK_PROJECT = { id: 'project-1', name: 'Fake phase 3 project', created_at: '2026-11-18T00:00:00Z', updated_at: '2026-11-18T00:00:00Z', settings: {} };
const MOCK_MODELS = [
  {
    id: 'ace-step-1.5',
    name: 'ACE-Step 1.5',
    task: 'music',
    backend: 'acestep',
    tier: 'A',
    installed: true,
    license_snapshot_incomplete: false,
    license_snapshot_hash: 'sha256:7129135712bf9154790f77cfc543833a3dce42640293a700c08b9c718556c952',
    license_accepted: true,
    license: {
      weights_license: 'MIT',
      commercial_ok: true,
      revenue_cap_usd: null,
      mau_cap: null,
      territory_exclusions: [],
      attribution_required: true,
      watermark_required: false,
    },
    source_url: 'https://github.com/ace-step/ACE-Step-1.5',
    notes: 'Default music backend.',
  },
  {
    id: 'ace-step-1.5-xl',
    name: 'ACE-Step 1.5 XL',
    task: 'music',
    backend: 'acestep',
    tier: 'A',
    installed: true,
    license_snapshot_incomplete: true,
    license_snapshot_hash: null,
    license_accepted: false,
    license: {
      weights_license: 'MIT',
      commercial_ok: true,
      revenue_cap_usd: null,
      mau_cap: null,
      territory_exclusions: [],
      attribution_required: true,
      watermark_required: false,
    },
    source_url: 'https://huggingface.co/ACE-Step/acestep-v15-xl-base',
    notes: 'Higher-quality music model.',
  },
  {
    id: 'demucs-htdemucs',
    name: 'Demucs (htdemucs)',
    task: 'separation',
    backend: 'demucs',
    tier: 'B',
    installed: false,
    license_snapshot_incomplete: true,
    restriction: 'Demucs CODE is MIT. The PRETRAINED WEIGHTS are not cleared for commercial use; htdemucs was trained on MUSDB18-HQ (largely CC BY-NC-SA / educational-only) plus undocumented Meta data. Treat as research-only.',
    license: {
      weights_license: 'research-only (code MIT; weights not commercially cleared)',
      commercial_ok: false,
      revenue_cap_usd: null,
      mau_cap: null,
      territory_exclusions: [],
      attribution_required: true,
      watermark_required: false,
    },
    source_url: 'https://github.com/adefossez/demucs',
    notes: 'External optional tool, never bundled.',
  },
];
const MOCK_SONG = {
  id: 'song-1',
  project_id: MOCK_PROJECT.id,
  title: 'Fake workspace song',
  prompt: 'a fake take for the phase 3 UI tests',
  lyrics: '[Instrumental]',
  instrumental: true,
  model_id: 'ace-step-1.5',
  created_at: '2026-11-18T00:00:00Z',
  updated_at: '2026-11-18T00:00:00Z',
};
const MOCK_GENERATION = {
  id: 'gen-1',
  song_id: MOCK_SONG.id,
  version: 1,
  status: 'succeeded',
  progress: 100,
  stage: 'done',
  seed: 42,
  model_id: 'ace-step-1.5',
  duration_s: 30,
  favorite: false,
  created_at: '2026-11-18T00:00:00Z',
};
const MOCK_ASSET = {
  id: 'asset-1',
  project_id: MOCK_PROJECT.id,
  song_id: MOCK_SONG.id,
  generation_id: MOCK_GENERATION.id,
  kind: 'audio',
  mime: 'audio/wav',
  duration_s: 30,
  metadata: { variant: 0, seed: 42, model: 'ace-step-1.5' },
};
const TINY_WAV = Buffer.concat([
  Buffer.from('RIFF'), Buffer.from([36, 0, 0, 0]), Buffer.from('WAVEfmt '),
  Buffer.from([16, 0, 0, 0, 1, 0, 1, 0, 64, 31, 0, 0, 128, 62, 0, 0, 2, 0, 16, 0]),
  Buffer.from('data'), Buffer.from([0, 0, 0, 0]),
]);

async function mockWorkspaceApi(page: Page, options: { ffmpeg?: boolean; demucs?: boolean } = {}) {
  await page.route('**/api/**', async (route: Route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();
    if (method === 'GET' && path === '/api/projects') {
      await route.fulfill({ json: { items: [MOCK_PROJECT], total: 1 } });
      return;
    }
    if (method === 'GET' && path === '/api/models') {
      await route.fulfill({ json: { items: MOCK_MODELS, total: MOCK_MODELS.length } });
      return;
    }
    if (method === 'GET' && path === '/api/health') {
      await route.fulfill({ json: { status: 'ok', version: '1.0.0', backends: { music: 'mock', music_available: true, music_capabilities: { repaint: true, cover: true, extend: true, max_variants: 8 } } } });
      return;
    }
    if (method === 'GET' && path === '/api/system') {
      await route.fulfill({
        json: {
          platform: 'test',
          python: '3.12',
          ffmpeg: { found: options.ffmpeg ?? false, path: options.ffmpeg ? 'C:/tools/ffmpeg.exe' : null },
          demucs: {
            found: options.demucs ?? false,
            path: options.demucs ? 'C:/tools/demucs.exe' : null,
            hint: "Demucs is not installed. Install it with 'pip install demucs' and put 'demucs' on PATH (or set OPENMUSIC_DEMUCS_PATH). OpenMusic Studio never bundles Demucs or its weights; the pretrained weights are research-only.",
          },
          disk_free_gb: 10,
          data_dir: 'C:/om',
        },
      });
      return;
    }
    if (method === 'GET' && path === `/api/songs/${MOCK_SONG.id}`) {
      await route.fulfill({ json: { ...MOCK_SONG, versions: [MOCK_GENERATION], assets: [MOCK_ASSET] } });
      return;
    }
    if (method === 'GET' && path === `/api/assets/${MOCK_ASSET.id}/file`) {
      await route.fulfill({ status: 200, contentType: 'audio/wav', body: TINY_WAV });
      return;
    }
    await route.fulfill({ status: 404, json: { error: { message: `Unexpected request ${method} ${path}` } } });
  });
  await page.addInitScript((id) => window.localStorage.setItem('openmusic-project', id), MOCK_PROJECT.id);
}

interface MockLibrarySong {
  id: string;
  title: string;
  prompt: string;
  model_id: string;
  instrumental: boolean;
  favorite: boolean;
  created_at?: string;
}

async function mockLibraryApi(page: Page, songs: MockLibrarySong[]) {
  await page.route('**/api/**', async (route: Route) => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    if (method === 'GET' && url.pathname === '/api/projects') {
      await route.fulfill({ json: { items: [MOCK_PROJECT], total: 1 } });
      return;
    }
    if (method === 'GET' && url.pathname === '/api/models') {
      await route.fulfill({ json: { items: MOCK_MODELS, total: MOCK_MODELS.length } });
      return;
    }
    if (method === 'GET' && url.pathname === '/api/health') {
      await route.fulfill({ json: { status: 'ok', version: '1.0.0', backends: { music: 'mock', music_available: true } } });
      return;
    }
    if (method === 'GET' && url.pathname === '/api/system') {
      await route.fulfill({ json: { platform: 'test', python: '3.12', ffmpeg: { found: false }, demucs: { found: false, hint: 'not installed' }, disk_free_gb: 10, data_dir: 'C:/om' } });
      return;
    }
    if (method === 'GET' && url.pathname === '/api/songs') {
      const model = url.searchParams.get('model');
      const instrumental = url.searchParams.get('instrumental');
      const favorite = url.searchParams.get('favorite');
      const search = url.searchParams.get('q')?.toLowerCase() ?? '';
      const since = url.searchParams.get('since');
      const until = url.searchParams.get('until');
      const items = songs.filter((song) => {
        if (url.searchParams.get('project_id') !== MOCK_PROJECT.id) return false;
        if (model && song.model_id !== model) return false;
        if (instrumental !== null && song.instrumental !== (instrumental === 'true')) return false;
        if (favorite === 'true' && !song.favorite) return false;
        if (favorite === 'false' && song.favorite) return false;
        if (search && !`${song.title}\n${song.prompt}`.toLowerCase().includes(search)) return false;
        const created = song.created_at ? Date.parse(song.created_at) : 0;
        if (since && created < Date.parse(since.length === 10 ? `${since}T00:00:00.000Z` : since)) return false;
        if (until && created > Date.parse(until.length === 10 ? `${until}T23:59:59.999Z` : until)) return false;
        return true;
      });
      await route.fulfill({ json: { items, total: items.length } });
      return;
    }
    await route.fulfill({ status: 404, json: { error: { message: `Unexpected request ${method} ${url.pathname}` } } });
  });
  await page.addInitScript((id) => window.localStorage.setItem('openmusic-project', id), MOCK_PROJECT.id);
}

test.describe('Phase 3 presets', () => {
  test('persona reference_asset_id is included in POST /api/songs', async ({ page }) => {
    await page.route('**/api/projects', (route) => route.fulfill({ json: { items: [MOCK_PROJECT], total: 1 } }));
    await page.route('**/api/models', (route) => route.fulfill({ json: { items: MOCK_MODELS.filter((m) => m.task === 'music'), total: 2 } }));
    await page.route('**/api/health', (route) => route.fulfill({ json: { status: 'ok', backends: { music: 'mock', music_available: true, music_capabilities: { max_variants: 8 } } } }));
    await page.route('**/api/presets**', (route) => route.fulfill({ json: { items: [{ id: 'p1', name: 'Ref persona', kind: 'persona', data: { model_id: 'ace-step-1.5', prompt: 'ref test', reference_asset_id: 'a_reference' } }], total: 1 } }));
    let posted: { reference_asset_id?: string } | undefined;
    await page.route('**/api/songs', async (route) => {
      posted = route.request().postDataJSON() as { reference_asset_id?: string };
      await route.fulfill({ status: 201, json: { song: { id: 's-new' }, generation: { id: 'g-new', status: 'queued' } } });
    });
    await page.addInitScript((id) => window.localStorage.setItem('openmusic-project', id), MOCK_PROJECT.id);
    await page.goto('/');
    await page.getByLabel('Load preset').selectOption({ label: 'Ref persona' });
    await page.getByLabel('Describe your song').fill('ref persona test');
    const songPost = page.waitForRequest((req) => req.method() === 'POST' && req.url().endsWith('/api/songs'));
    await page.getByRole('button', { name: /Generate song/ }).click();
    await songPost;
    expect(posted?.reference_asset_id).toBe('a_reference');
  });

  test('music model picker excludes Demucs separation models', async ({ page }) => {
    await page.route('**/api/projects', (route) => route.fulfill({ json: { items: [MOCK_PROJECT], total: 1 } }));
    await page.route('**/api/models', (route) => route.fulfill({ json: { items: MOCK_MODELS, total: MOCK_MODELS.length } }));
    await page.route('**/api/health', (route) => route.fulfill({ json: { status: 'ok', backends: { music: 'mock', music_available: true, music_capabilities: { max_variants: 8 } } } }));
    await page.addInitScript((id) => window.localStorage.setItem('openmusic-project', id), MOCK_PROJECT.id);
    await page.goto('/');
    const options = page.getByLabel('Music model').locator('option');
    const labels = await options.allTextContents();
    expect(labels.join('\n')).not.toMatch(/Demucs/);
  });

  test('style preset save → apply round-trip and persona apply sets model, prompt, and seed', async ({ page, request }) => {
    test.setTimeout(60000);
    await waitForBackend(request);
    const runTag = Date.now().toString(36);
    const styleName = `Dreamy synthwave ${runTag}`;
    const personaName = `Vinyl persona ${runTag}`;
    const restrictedName = `Restricted persona ${runTag}`;
    await page.goto('/');
    await createProjectViaUi(page, `P3 presets ${runTag}`);

    await page.getByLabel('Describe your song').fill('dreamy synthwave with female vocal');
    await page.getByRole('button', { name: /Advanced settings/ }).click();
    await page.getByLabel('BPM').fill('110');
    await page.getByLabel('Key').fill('A Minor');
    await page.getByLabel('Seed').fill('42');

    await page.getByRole('button', { name: 'Save as style preset', exact: true }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByRole('heading', { name: 'Save as style preset' })).toBeVisible();
    await dialog.getByLabel('Preset name').fill(styleName);
    const created = page.waitForResponse((response) => response.request().method() === 'POST' && response.url().endsWith('/api/presets'));
    await dialog.getByRole('button', { name: 'Save preset', exact: true }).click();
    expect((await created).status()).toBe(201);
    await expect(page.getByText(`Style · ${styleName}`)).toBeVisible();

    const saved = await (await request.get('/api/presets?kind=style')).json() as { items: Array<{ name: string; data: { prompt?: string; params?: { bpm?: number; key?: string } } }> };
    const preset = saved.items.find((item) => item.name === styleName);
    expect(preset?.data.prompt).toBe('dreamy synthwave with female vocal');
    expect(preset?.data.params?.bpm).toBe(110);
    expect(preset?.data.params?.key).toBe('A Minor');

    await page.getByLabel('Describe your song').fill('changed prompt');
    await page.getByLabel('Seed').fill('999');
    await page.getByLabel('Load preset').selectOption({ label: styleName });
    await expect(page.getByLabel('Describe your song')).toHaveValue('dreamy synthwave with female vocal');
    await expect(page.getByLabel('Seed')).toHaveValue('42');
    await expect(page.getByLabel('BPM')).toHaveValue('110');
    await expect(page.getByLabel('Key')).toHaveValue('A Minor');

    const persona = await request.post('/api/presets', {
      data: {
        name: personaName,
        kind: 'persona',
        data: {
          model_id: 'ace-step-1.5-xl',
          prompt: 'vinyl jazz trio with brushed drums',
          seed: 1234,
          params: { duration_s: 45, bpm: 92, key: 'Db Major', variants: 1, thinking: true },
          reference_asset_id: 'a_reference',
        },
      },
    });
    expect(persona.status()).toBe(201);
    const restricted = await request.post('/api/presets', {
      data: {
        name: restrictedName,
        kind: 'persona',
        data: { model_id: 'levo-2', prompt: 'academic-only choir', params: { duration_s: 30 } },
      },
    });
    expect(restricted.status()).toBe(201);

    await page.reload();
    await expect(page.getByLabel('Music model')).toContainText('ACE-Step 1.5 XL');
    await page.getByLabel('Load preset').selectOption({ label: personaName });
    await page.getByRole('button', { name: /Advanced settings/ }).click();
    await expect(page.getByLabel('Describe your song')).toHaveValue('vinyl jazz trio with brushed drums');
    await expect(page.getByLabel('Seed')).toHaveValue('1234');
    await expect(page.getByLabel('Music model')).toHaveValue('ace-step-1.5-xl');
    await expect(page.getByText(`Persona · ${personaName}`)).toBeVisible();
    await expect(page.getByText('Reference audio')).toBeVisible();
    await expect(page.getByLabel('Duration')).toHaveValue('45');
    await expect(page.getByLabel('BPM')).toHaveValue('92');
    await expect(page.getByLabel('Key')).toHaveValue('Db Major');

    await page.getByLabel('Load preset').selectOption({ label: restrictedName });
    const warning = page.locator('.preset-warning');
    await expect(warning).toContainText('Academic, research and education purposes only');
    await expect(page.getByLabel('Music model')).toHaveValue('ace-step-1.5-xl');
    await expect(page.getByLabel('Describe your song')).toHaveValue('vinyl jazz trio with brushed drums');
  });

  test('lyrics template applies its lyrics in Custom mode', async ({ page, request }) => {
    await waitForBackend(request);
    const lyricsName = `Rain verse ${Date.now().toString(36)}`;
    const project = await createProjectViaApi(request, 'P3 lyrics presets');
    const preset = await request.post('/api/presets', {
      data: { name: lyricsName, kind: 'lyrics', data: { lyrics: '[Verse]\nRain on the studio window' } },
    });
    expect(preset.status()).toBe(201);

    await page.goto('/');
    await page.evaluate((id) => window.localStorage.setItem('openmusic-project', id), project.id);
    await page.reload();
    await page.getByRole('tab', { name: /Custom/ }).click();
    await page.getByLabel('Load preset').selectOption({ label: lyricsName });
    await expect(page.locator('#lyrics')).toHaveValue('[Verse]\nRain on the studio window');
    await expect(page.getByText(`Lyrics · ${lyricsName}`)).toBeVisible();
  });
});

test.describe('Phase 3 library', () => {
  test('project, model, instrumental, favorite filters and search narrow the grid', async ({ page }) => {
    const songs: MockLibrarySong[] = [
      { id: 'song-neon', title: 'Neon Night Drive', prompt: 'synthwave cruising after dark', model_id: 'ace-step-1.5', instrumental: false, favorite: true },
      { id: 'song-piano', title: 'Quiet Piano', prompt: 'soft piano for a still room', model_id: 'ace-step-1.5', instrumental: true, favorite: false },
      { id: 'song-choir', title: 'Midnight Choir', prompt: 'night vocals in a cathedral', model_id: 'ace-step-1.5-xl', instrumental: false, favorite: false },
    ];
    await mockLibraryApi(page, songs);
    const songQueries: string[] = [];
    page.on('request', (requestEvent) => {
      if (requestEvent.url().includes('/api/songs?')) songQueries.push(requestEvent.url());
    });
    await page.goto('/library');

    await expect(page.locator('.song-card')).toHaveCount(3);
    await expect(page.locator('.song-card', { hasText: 'Neon Night Drive' })).toContainText('♥');

    await page.getByLabel('Filter by type').selectOption('instrumental');
    await expect(page.locator('.song-card')).toHaveCount(1);
    await expect(page.locator('.song-card', { hasText: 'Quiet Piano' })).toBeVisible();
    await expect.poll(() => songQueries.some((url) => url.includes('instrumental=true'))).toBe(true);

    await page.getByLabel('Search songs').fill('night');
    await expect(page.locator('.song-card')).toHaveCount(0);
    await expect(page.getByText('No matches yet')).toBeVisible();

    await page.getByLabel('Filter by type').selectOption('all');
    await expect(page.locator('.song-card')).toHaveCount(2);
    await expect(page.locator('.song-card', { hasText: 'Neon Night Drive' })).toBeVisible();
    await expect(page.locator('.song-card', { hasText: 'Midnight Choir' })).toBeVisible();
    await expect.poll(() => songQueries.some((url) => url.includes('q=night'))).toBe(true);

    await page.getByLabel('Filter by model').selectOption('ace-step-1.5-xl');
    await expect(page.locator('.song-card')).toHaveCount(1);
    await expect(page.locator('.song-card', { hasText: 'Midnight Choir' })).toBeVisible();
    await expect.poll(() => songQueries.some((url) => url.includes('model=ace-step-1.5-xl'))).toBe(true);

    await page.getByLabel('Filter by model').selectOption('all');
    await page.getByLabel('Search songs').fill('');
    await page.getByRole('button', { name: /Favorites/ }).click();
    await expect(page.locator('.song-card')).toHaveCount(1);
    await expect(page.locator('.song-card', { hasText: 'Neon Night Drive' })).toBeVisible();
    await expect.poll(() => songQueries.some((url) => url.includes('favorite=true'))).toBe(true);

    await page.getByLabel('Search songs').fill('piano');
    await expect(page.getByText('No matches yet')).toBeVisible();
  });

  test('since and until date filters query the API and clear cleanly', async ({ page }) => {
    const songs: MockLibrarySong[] = [
      { id: 'song-old', title: 'Early Track', prompt: 'old', model_id: 'ace-step-1.5', instrumental: false, favorite: false, created_at: '2026-01-05T12:00:00Z' },
      { id: 'song-mid', title: 'Middle Track', prompt: 'mid', model_id: 'ace-step-1.5', instrumental: false, favorite: false, created_at: '2026-02-15T12:00:00Z' },
      { id: 'song-new', title: 'Late Track', prompt: 'new', model_id: 'ace-step-1.5', instrumental: false, favorite: false, created_at: '2026-03-20T12:00:00Z' },
    ];
    await mockLibraryApi(page, songs);
    const songQueries: string[] = [];
    page.on('request', (requestEvent) => {
      if (requestEvent.url().includes('/api/songs?')) songQueries.push(requestEvent.url());
    });
    await page.goto('/library');
    await expect(page.locator('.song-card')).toHaveCount(3);

    await page.getByLabel('Since date').fill('2026-02-01');
    await expect(page.locator('.song-card')).toHaveCount(2);
    await expect.poll(() => songQueries.some((url) => url.includes('since=2026-02-01'))).toBe(true);

    await page.getByLabel('Until date').fill('2026-02-28');
    await expect(page.locator('.song-card')).toHaveCount(1);
    await expect(page.locator('.song-card', { hasText: 'Middle Track' })).toBeVisible();
    await expect.poll(() => songQueries.some((url) => url.includes('until=2026-02-28'))).toBe(true);

    await page.getByLabel('Since date').fill('');
    await page.getByLabel('Until date').fill('');
    await expect(page.locator('.song-card')).toHaveCount(3);
  });
});

test.describe('Phase 3 training', () => {
  test('server-down state is honest and never simulates progress', async ({ page, request }) => {
    await waitForBackend(request);
    const project = await createProjectViaApi(request, 'P3 training offline');
    const datasetCalls: string[] = [];
    page.on('request', (requestEvent) => {
      if (requestEvent.url().includes('/api/lora/dataset')) datasetCalls.push(requestEvent.url());
    });
    await page.addInitScript((id) => window.localStorage.setItem('openmusic-project', id), project.id);
    await page.goto('/training');

    await expect(page.getByRole('link', { name: /Training/ })).toBeVisible();
    const unavailable = page.locator('.training-unavailable');
    await expect(unavailable).toBeVisible();
    await expect(unavailable).toContainText('LoRA training requires the local ACE-Step server (start it and retry)');
    await expect(unavailable).toContainText('uv run acestep-api');
    await expect(unavailable).toContainText('No progress is simulated');
    await expect(page.getByRole('button', { name: 'Prepare dataset' })).toHaveCount(0);
    await expect(page.getByRole('progressbar')).toHaveCount(0);
    await expect(page.getByRole('button', { name: 'Check again' })).toBeVisible();
    expect(datasetCalls).toEqual([]);
  });

  test('a fake ACE-Step flow shows real preprocess progress, training status, stop, and export', async ({ page }) => {
    test.setTimeout(60000);
    const projectId = 'p-training-fake';
    const songs = Array.from({ length: 8 }, (_, index) => ({
      id: `s-train-${index + 1}`,
      project_id: projectId,
      title: `Training song ${index + 1}`,
      prompt: `prompt ${index + 1}`,
      model_id: 'ace-step-1.5',
      instrumental: index % 2 === 0,
    }));
    let preprocessReads = 0;
    let trainingStarted = false;
    let trainingStopped = false;
    let datasetBody: unknown;
    let trainBody: unknown;
    let exportBody: unknown;

    await page.route('**/api/**', async (route: Route) => {
      const request = route.request();
      const url = new URL(request.url());
      const method = request.method();
      const path = url.pathname;

      if (method === 'GET' && path === '/api/projects') {
        await route.fulfill({ json: { items: [{ id: projectId, name: 'Fake training project', settings: {} }], total: 1 } });
        return;
      }
      if (method === 'GET' && path === '/api/models') {
        await route.fulfill({ json: { items: [], total: 0 } });
        return;
      }
      if (method === 'GET' && path === '/api/health') {
        await route.fulfill({ json: { status: 'ok', version: '1.0.0', backends: { music: 'mock', music_available: true } } });
        return;
      }
      if (method === 'GET' && path === '/api/system') {
        await route.fulfill({ json: { platform: 'test', python: '3.12', ffmpeg: { found: false }, demucs: { found: false, hint: 'Demucs is not installed.' }, disk_free_gb: 10, data_dir: 'C:/om' } });
        return;
      }
      if (method === 'GET' && path === '/api/songs') {
        await route.fulfill({ json: { items: songs, total: songs.length } });
        return;
      }
      if (method === 'GET' && path.startsWith('/api/songs/')) {
        const song = songs.find((item) => item.id === path.split('/').pop());
        if (!song) { await route.fulfill({ status: 404, json: { error: { message: 'Song not found' } } }); return; }
        await route.fulfill({
          json: {
            ...song,
            lyrics: null,
            versions: [{ id: `g-${song.id}`, version: 1, status: 'succeeded', model_id: song.model_id }],
            assets: [{ id: `a-${song.id}`, kind: 'audio', generation_id: `g-${song.id}`, duration_s: 30, metadata: {} }],
          },
        });
        return;
      }
      if (method === 'GET' && path === '/api/lora/training/status') {
        if (trainingStopped) {
          await route.fulfill({ json: { is_training: false, current_step: 12, current_loss: 0.25, status: 'Stopped', loss_history: [{ step: 12, loss: 0.25 }], error: null, config: { lora_rank: 32 } } });
        } else if (trainingStarted) {
          await route.fulfill({ json: { is_training: true, current_step: 12, current_loss: 0.25, status: 'Epoch 1/2', loss_history: [{ step: 8, loss: 0.42 }, { step: 12, loss: 0.25 }], error: null, config: { lora_rank: 32 }, tensorboard_url: 'http://127.0.0.1:6006' } });
        } else {
          await route.fulfill({ json: { is_training: false, current_step: 0, current_loss: null, status: 'Idle', loss_history: [], error: null, config: null } });
        }
        return;
      }
      if (method === 'POST' && path === '/api/lora/dataset') {
        datasetBody = request.postDataJSON();
        await route.fulfill({ json: { task_id: 'prep-1', tensor_dir: 'C:/om/lora/tensors' } });
        return;
      }
      if (method === 'GET' && path === '/api/lora/preprocess/prep-1') {
        preprocessReads += 1;
        if (preprocessReads <= 1) {
          await route.fulfill({ json: { task_id: 'prep-1', status: 'running', progress: 'Preprocessing 4/8', current: 4, total: 8 } });
        } else {
          await route.fulfill({ json: { task_id: 'prep-1', status: 'completed', progress: 'Preprocessing 8/8', current: 8, total: 8 } });
        }
        return;
      }
      if (method === 'POST' && path === '/api/lora/train') {
        trainBody = request.postDataJSON();
        trainingStarted = true;
        await route.fulfill({ json: { message: 'Training started', tensor_dir: 'C:/om/lora/tensors', output_dir: 'C:/om/lora/output' } });
        return;
      }
      if (method === 'POST' && path === '/api/lora/training/stop') {
        trainingStopped = true;
        await route.fulfill({ json: { message: 'Stopping training...' } });
        return;
      }
      if (method === 'POST' && path === '/api/lora/export') {
        exportBody = request.postDataJSON();
        await route.fulfill({ json: { message: 'LoRA exported successfully', export_path: 'C:/om/lora/exports/run-1' } });
        return;
      }
      await route.fulfill({ status: 404, json: { error: { message: `Unexpected request ${method} ${path}` } } });
    });

    await page.addInitScript((id) => window.localStorage.setItem('openmusic-project', id), projectId);
    await page.goto('/training');

    await expect(page.getByText('8 finished songs available')).toBeVisible();
    await expect(page.locator('.training-live')).toContainText('No active training run');
    await expect(page.getByRole('progressbar')).toHaveCount(0);

    await page.getByRole('button', { name: 'Select up to 20' }).click();
    await expect(page.locator('.training-song.selected')).toHaveCount(8);
    await page.getByRole('button', { name: 'Prepare dataset', exact: true }).click();

    const preprocessBar = page.getByRole('progressbar', { name: 'Preprocessing progress' });
    await expect(preprocessBar).toBeVisible();
    await expect(preprocessBar).toHaveAttribute('aria-valuenow', '50');
    await expect(page.getByText('Dataset ready')).toBeVisible({ timeout: 10000 });
    await expect(page.getByRole('progressbar')).toHaveCount(0);
    expect(datasetBody).toMatchObject({ name: 'My LoRA dataset', song_ids: songs.map((song) => song.id) });

    await page.getByRole('button', { name: 'Start training', exact: true }).click();
    expect(trainBody).toMatchObject({
      tensor_dir: 'C:/om/lora/tensors',
      type: 'lora',
      lora_rank: 32,
      lora_alpha: 64,
      learning_rate: 0.0001,
      train_epochs: 10,
    });
    await expect(page.locator('.training-live')).toContainText('Epoch 1/2');
    await expect(page.locator('.training-stats')).toContainText('12');
    await expect(page.locator('.training-stats')).toContainText('0.2500');
    await expect(page.getByLabel('Training log tail')).toContainText('step 12 · loss 0.2500');
    await expect(page.getByRole('link', { name: /TensorBoard/ })).toHaveAttribute('href', 'http://127.0.0.1:6006');
    await expect(page.getByRole('progressbar')).toHaveCount(0);

    await page.getByRole('button', { name: 'Export adapter', exact: true }).click();
    await expect(page.getByText('Export ready:')).toBeVisible();
    await expect(page.getByText('C:/om/lora/exports/run-1')).toBeVisible();
    expect(exportBody).toMatchObject({ lora_output_dir: 'C:/om/lora/output' });

    const stopRequest = page.waitForRequest((request) => request.method() === 'POST' && new URL(request.url()).pathname === '/api/lora/training/stop');
    await page.getByRole('button', { name: 'Stop training', exact: true }).click();
    await stopRequest;
    await expect(page.locator('.training-live')).toContainText('No active training run');
    await expect(page.locator('.training-live')).toContainText('Stopped');
  });

  test('VRAM guidance, smoke preset, LoKr defaults, and error banner', async ({ page }) => {
    const projectId = 'p-training-12gb';
    await page.route('**/api/**', async (route: Route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      const method = request.method();
      if (method === 'GET' && path === '/api/projects') {
        await route.fulfill({ json: { items: [{ id: projectId, name: 'VRAM UX', settings: {} }], total: 1 } });
        return;
      }
      if (method === 'GET' && path === '/api/models') {
        await route.fulfill({ json: { items: [], total: 0 } });
        return;
      }
      if (method === 'GET' && path === '/api/health') {
        await route.fulfill({ json: { status: 'ok', backends: { music: 'mock', music_available: true } } });
        return;
      }
      if (method === 'GET' && path === '/api/system') {
        await route.fulfill({ json: { platform: 'test', python: '3.12', ffmpeg: { found: false }, demucs: { found: false }, disk_free_gb: 10, data_dir: 'C:/om' } });
        return;
      }
      if (method === 'GET' && path === '/api/songs') {
        await route.fulfill({ json: { items: [], total: 0 } });
        return;
      }
      if (method === 'GET' && path === '/api/lora/training/status') {
        await route.fulfill({
          json: {
            is_training: false,
            current_step: 0,
            current_loss: null,
            status: 'Failed: CUDA out of memory',
            loss_history: [],
            error: 'CUDA ran out of memory during LoRA training. On a 12 GB GPU use clips ≤60 s, keep train_batch_size=1, close other GPU apps, or use a GPU with 16 GB+ VRAM.',
            config: null,
          },
        });
        return;
      }
      await route.fulfill({ status: 404, json: { error: { message: `Unexpected ${method} ${path}` } } });
    });

    await page.addInitScript((id) => window.localStorage.setItem('openmusic-project', id), projectId);
    await page.goto('/training');

    await expect(page.getByRole('note', { name: 'LoRA VRAM requirements' })).toContainText('16 GB VRAM minimum');
    await expect(page.getByRole('note', { name: 'LoRA VRAM requirements' })).toContainText('20 GB+ recommended');

    await page.getByLabel('Adapter type').selectOption('lokr');
    await expect(page.getByLabel('Learning rate')).toHaveValue('0.03');
    await expect(page.getByLabel('Epochs')).toHaveValue('500');

    await page.getByLabel('Adapter type').selectOption('lora');
    await expect(page.getByLabel('Learning rate')).toHaveValue('0.0001');
    await expect(page.getByLabel('Epochs')).toHaveValue('10');

    await page.getByRole('button', { name: '12 GB Safe Smoke Preset', exact: true }).click();
    await expect(page.getByLabel('Adapter type')).toHaveValue('lora');
    await expect(page.getByLabel('Rank')).toHaveValue('8');
    await expect(page.getByLabel('Alpha')).toHaveValue('16');
    await expect(page.getByLabel('Learning rate')).toHaveValue('0.0001');
    await expect(page.getByLabel('Epochs')).toHaveValue('1');

    await expect(page.locator('.training-live').getByRole('alert')).toContainText('12 GB GPU');
  });
});

test.describe('Phase 3 stems', () => {
  test('missing Demucs shows install instructions and never calls the stems API', async ({ page }) => {
    await mockWorkspaceApi(page, { ffmpeg: true, demucs: false });
    const stemCalls: string[] = [];
    page.on('request', (requestEvent) => {
      if (requestEvent.url().includes('/api/stems') && requestEvent.method() === 'POST') stemCalls.push(requestEvent.url());
    });

    await page.goto('/songs/song-1');
    await expect(page.getByRole('heading', { name: 'Fake workspace song', level: 1 })).toBeVisible();
    await page.getByRole('button', { name: '⌁ Separate stems', exact: true }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog.getByRole('heading', { name: 'Separate stems with Demucs' })).toBeVisible();
    await expect(dialog).toContainText('Weights caveat · research-only');
    await expect(dialog).toContainText('MUSDB18-HQ');
    await expect(dialog).toContainText("Demucs isn't installed on this computer.");
    await expect(dialog).toContainText("pip install demucs");
    await expect(dialog).toContainText('external Demucs downloads ~84 MB weights on first run');
    await expect(dialog.getByRole('link', { name: /View archived license/ })).toHaveAttribute('href', '/api/licenses/demucs-htdemucs');
    const installButton = dialog.getByRole('button', { name: 'Install Demucs to continue' });
    await expect(installButton).toBeDisabled();
    expect(stemCalls).toEqual([]);
  });

  test('a fake Demucs job renders progress, all four stems, playback, and downloads', async ({ page }) => {
    await mockWorkspaceApi(page, { ffmpeg: true, demucs: true });

    const stemReads = { count: 0 };
    const stemNames = ['vocals', 'drums', 'bass', 'other'];
    const stemAssets = Object.fromEntries(stemNames.map((name) => [name, `a-stem-${name}`]));
    await page.route('**/api/stems', async (route) => {
      const body = route.request().postDataJSON() as { asset_id?: string; model?: string };
      expect(body.model).toBe('htdemucs');
      expect(body.asset_id).toBe(MOCK_ASSET.id);
      await route.fulfill({ json: { job_id: 'job-1' } });
    });
    await page.route('**/api/stems/job-1', async (route) => {
      stemReads.count += 1;
      if (stemReads.count <= 2) {
        await route.fulfill({ json: { status: 'running', progress: 40, stage: 'separating', stems: [] } });
      } else {
        await route.fulfill({
          json: {
            status: 'succeeded',
            progress: 100,
            stage: 'done',
            stems: stemNames.map((name) => ({ name, asset_id: stemAssets[name] })),
          },
        });
      }
    });
    const exportPosts: Array<{ asset_id?: string; format?: string }> = [];
    await page.route('**/api/exports', async (route) => {
      const body = route.request().postDataJSON() as { asset_id?: string; format?: string };
      exportPosts.push(body);
      const exportId = `export-${body.asset_id ?? 'stem'}`;
      await route.fulfill({ json: { export_id: exportId, status: 'succeeded' } });
    });
    await page.route('**/api/exports/export-*/file', (route) => route.fulfill({ status: 200, contentType: 'audio/wav', body: TINY_WAV }));

    await page.goto('/songs/song-1');
    await expect(page.getByRole('heading', { name: 'Fake workspace song', level: 1 })).toBeVisible();
    await page.getByRole('button', { name: '⌁ Separate stems', exact: true }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('MUSDB18-HQ');
    const stemPost = page.waitForRequest((request) => isPost(request, '/api/stems'));
    await dialog.getByRole('button', { name: 'Separate stems', exact: true }).click();
    await stemPost;

    const progressBar = page.getByRole('progressbar', { name: 'Stem separation progress' });
    await expect(progressBar).toBeVisible();
    await expect(progressBar).toHaveAttribute('aria-valuenow', '40');
    await expect(page.getByText('Stems are ready. Play or download each file below.')).toBeVisible({ timeout: 15000 });
    await expect(page.locator('.stem-row')).toHaveCount(4);
    await expect(page.locator('.stem-name')).toHaveText(['vocals', 'drums', 'bass', 'other']);

    await page.getByRole('button', { name: 'Play vocals stem' }).click();
    await expect(page.locator('audio')).toHaveAttribute('src', /\/api\/assets\/a-stem-vocals\/file$/);

    for (const name of stemNames) {
      await expectDownload(page, () => page.getByRole('button', { name: `Download ${name} stem` }).click(), new RegExp(`-${name}\\.wav$`));
    }
    expect(exportPosts.length).toBe(4);
    exportPosts.forEach((body) => {
      expect(body.format).toBe('wav');
      expect(Object.values(stemAssets)).toContain(body.asset_id);
    });
  });
});

test.describe('Phase 3 exports and tool status', () => {
  test('FFmpeg missing disables MP3 and FLAC with the exact SPEC message', async ({ page }) => {
    await mockWorkspaceApi(page, { ffmpeg: false, demucs: false });
    await page.goto('/songs/song-1');
    await expect(page.getByRole('heading', { name: 'Fake workspace song', level: 1 })).toBeVisible();

    await page.getByRole('button', { name: '↧ Export', exact: true }).click();
    const menu = page.getByRole('menu');
    await expect(menu.getByRole('menuitem', { name: /WAV/ })).toBeEnabled();
    await expect(menu.getByRole('menuitem', { name: /MP3/ })).toBeDisabled();
    await expect(menu.getByRole('menuitem', { name: /FLAC/ })).toBeDisabled();
    await expect(menu.getByText(FFMPEG_SPEC_MESSAGE)).toBeVisible();
    await expect(menu.getByRole('menuitem', { name: /MP3/ })).toHaveAttribute('title', FFMPEG_SPEC_MESSAGE);
    await expect(menu.getByRole('menuitem', { name: /FLAC/ })).toHaveAttribute('title', FFMPEG_SPEC_MESSAGE);
  });

  test('FFmpeg present enables MP3 and FLAC exports that produce downloads', async ({ page }) => {
    await mockWorkspaceApi(page, { ffmpeg: true, demucs: true });
    const formats: string[] = [];
    await page.route('**/api/exports', async (route) => {
      const body = route.request().postDataJSON() as { format?: string };
      formats.push(body.format ?? '');
      await route.fulfill({ json: { export_id: `export-${body.format}`, status: 'succeeded' } });
    });
    await page.route('**/api/exports/export-*/file', (route) => {
      const format = new URL(route.request().url()).pathname.split('/').pop()?.replace('export-', '') ?? 'bin';
      const contentType = format === 'mp3' ? 'audio/mpeg' : 'audio/flac';
      return route.fulfill({ status: 200, contentType, body: Buffer.from(`FAKE-${format.toUpperCase()}`) });
    });

    await page.goto('/songs/song-1');
    await expect(page.getByRole('heading', { name: 'Fake workspace song', level: 1 })).toBeVisible();

    await page.getByRole('button', { name: '↧ Export', exact: true }).click();
    const menu = page.getByRole('menu');
    await expect(menu.getByRole('menuitem', { name: /MP3/ })).toBeEnabled();
    await expect(menu.getByRole('menuitem', { name: /FLAC/ })).toBeEnabled();
    await expect(menu.getByText(FFMPEG_SPEC_MESSAGE)).toHaveCount(0);

    await expectDownload(page, () => menu.getByRole('menuitem', { name: /MP3/ }).click(), /\.mp3$/);
    await page.getByRole('button', { name: '↧ Export', exact: true }).click();
    await expectDownload(page, () => menu.getByRole('menuitem', { name: /FLAC/ }).click(), /\.flac$/);
    expect(formats).toEqual(['mp3', 'flac']);
  });

  test('Settings and Models surface Demucs status, Tier B badge, restriction text, and archived license', async ({ page, request }) => {
    await waitForBackend(request);
    await page.route('**/api/system', (route) => route.fulfill({
      json: {
        platform: 'test',
        python: '3.12',
        ffmpeg: { found: false, path: null },
        demucs: { found: true, path: 'C:\\tools\\demucs.exe', hint: '' },
        disk_free_gb: 10,
        data_dir: 'C:/om',
      },
    }));
    await page.goto('/settings');
    const demucsRow = page.locator('.demucs-setting');
    await expect(demucsRow).toContainText('Available');
    await expect(demucsRow).toContainText('C:\\tools\\demucs.exe');
    await expect(demucsRow).toContainText('research-only weights');

    await page.goto('/models');
    await page.getByRole('button', { name: /Restricted models/ }).click();
    const demucsCard = page.locator('article').filter({ has: page.getByRole('heading', { name: 'Demucs (htdemucs)' }) });
    await expect(demucsCard).toBeVisible();
    await expect(demucsCard).toContainText('TIER B');
    await expect(demucsCard).toContainText('research-only');
    await expect(demucsCard).toContainText('MUSDB18-HQ');
    const licensePopup = page.waitForEvent('popup');
    await demucsCard.getByRole('link', { name: /View license/ }).click();
    const licensePage = await licensePopup;
    await licensePage.waitForLoadState();
    expect(licensePage.url()).toContain('/api/licenses/demucs-htdemucs');
    await expect(licensePage.locator('body')).toContainText('MUSDB18-HQ');
    await expect(licensePage.locator('body')).toContainText('research');
  });
});
