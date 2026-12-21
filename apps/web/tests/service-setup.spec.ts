import { expect, test, type Page, type Route } from '@playwright/test';

const MOSS_HINT =
  'MOSS-SoundEffect is not installed or its local service is not running. OpenMusic Studio never bundles MOSS weights and never downloads them for you.';

const KOKORO_HINT =
  'Kokoro-82M is not installed or its local TTS service is not running. OpenMusic Studio never bundles Kokoro weights and never downloads them for you.';

const DEMUCS_HINT =
  "Demucs is not installed. Install it with 'pip install demucs' and put 'demucs' on PATH";

const FFMPEG_HINT = "FFmpeg isn't installed. Export to WAV still works; MP3 and stems need FFmpeg.";

type ServiceMockOptions = {
  music?: 'mock' | 'acestep';
  musicAvailable?: boolean;
  ffmpegFound?: boolean;
  demucsFound?: boolean;
  mossAvailable?: boolean;
  kokoroAvailable?: boolean;
  kokoroMock?: boolean;
};

async function mockServiceSetupApi(page: Page, options: ServiceMockOptions = {}) {
  const music = options.music ?? 'mock';
  const musicAvailable = options.musicAvailable ?? music === 'mock';
  const ffmpegFound = options.ffmpegFound ?? false;
  const demucsFound = options.demucsFound ?? false;
  const mossAvailable = options.mossAvailable ?? false;
  const kokoroAvailable = options.kokoroAvailable ?? false;
  const kokoroMock = options.kokoroMock ?? !kokoroAvailable;

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();

    if (method === 'GET' && path === '/api/health') {
      await route.fulfill({
        json: {
          status: 'ok',
          version: '1.0.0',
          backends: {
            music,
            music_available: musicAvailable,
            music_url: music === 'acestep' ? 'http://127.0.0.1:8001' : undefined,
            music_error: music === 'acestep' && !musicAvailable ? 'connection refused' : null,
          },
        },
      });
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
      await route.fulfill({
        json: {
          platform: 'test',
          python: '3.12',
          data_dir: 'C:\\OpenMusic\\data',
          ffmpeg: { found: ffmpegFound, path: ffmpegFound ? 'C:\\ffmpeg\\bin\\ffmpeg.exe' : null },
          video: {
            available: ffmpegFound,
            hint: ffmpegFound ? null : FFMPEG_HINT,
          },
          demucs: {
            found: demucsFound,
            path: demucsFound ? 'C:\\venv\\Scripts\\demucs.exe' : null,
            hint: demucsFound ? null : `${DEMUCS_HINT} (or set OPENMUSIC_DEMUCS_PATH). OpenMusic Studio never bundles Demucs or its weights; the pretrained weights are research-only.`,
          },
          disk_free_gb: 42,
        },
      });
      return;
    }

    if (method === 'GET' && path === '/api/sfx/models') {
      await route.fulfill({
        json: {
          backend: mossAvailable ? 'moss' : 'mock',
          mock: !mossAvailable,
          total: 1,
          items: [
            {
              id: 'moss-sfx-2.0',
              name: 'MOSS SFX 2.0',
              backend: 'moss',
              active_backend: mossAvailable ? 'moss' : 'mock',
              available: mossAvailable,
              generation_available: mossAvailable,
              allowed: true,
              install_hint: mossAvailable ? null : MOSS_HINT,
              license: { weights_license: 'apache-2.0' },
            },
          ],
        },
      });
      return;
    }

    if (method === 'GET' && path === '/api/tts/voices') {
      await route.fulfill({
        json: {
          backend: kokoroMock ? 'mock' : 'kokoro',
          mock: kokoroMock,
          model: 'kokoro-82m',
          available: kokoroAvailable,
          status: kokoroAvailable ? 'ok' : 'error',
          busy: false,
          total: kokoroAvailable ? 2 : 0,
          items: kokoroAvailable
            ? [
                { id: 'af_heart', name: 'Heart', kind: 'voice', experimental: false, available: true },
                { id: 'af_bella', name: 'Bella', kind: 'voice', experimental: false, available: true },
              ]
            : [],
          install_hint: kokoroAvailable ? null : KOKORO_HINT,
          mock_voices: [],
        },
      });
      return;
    }

    await route.fulfill({ status: 404, json: { error: { message: `Unexpected local API request: ${method} ${path}` } } });
  });
}

test('Settings local setup lists ACE-Step, MOSS, Kokoro, FFmpeg, and Demucs with honest missing status', async ({ page }) => {
  await mockServiceSetupApi(page, {
    music: 'acestep',
    musicAvailable: false,
    mossAvailable: false,
    kokoroAvailable: false,
  });
  await page.goto('/settings');

  await expect(page.getByRole('heading', { name: 'Local setup' })).toBeVisible();
  await expect(page.locator('[data-service="acestep"]')).toContainText('Selected · not reachable');
  await expect(page.locator('[data-service="acestep"]')).toContainText('uv run acestep-api');
  await expect(page.locator('[data-service="moss"]')).toContainText('Mock SFX backend active');
  await expect(page.locator('[data-service="moss"]')).toContainText(MOSS_HINT);
  await expect(page.locator('[data-service="kokoro"]')).toContainText(KOKORO_HINT);
  await expect(page.locator('[data-service="ffmpeg"]')).toContainText('Not detected');
  await expect(page.locator('[data-service="ffmpeg"]')).toContainText(FFMPEG_HINT);
  await expect(page.locator('[data-service="demucs"]')).toContainText('Not detected');
  await expect(page.locator('[data-service="demucs"]')).toContainText(DEMUCS_HINT);
  await expect(page.locator('[data-service="acestep"]')).not.toContainText('Service reachable');
});

test('Settings local setup shows reachable labels only when the API reports availability', async ({ page }) => {
  await mockServiceSetupApi(page, {
    music: 'acestep',
    musicAvailable: true,
    ffmpegFound: true,
    demucsFound: true,
    mossAvailable: true,
    kokoroAvailable: true,
    kokoroMock: false,
  });
  await page.goto('/settings');

  await expect(page.locator('[data-service="acestep"]')).toContainText('Service reachable');
  await expect(page.locator('[data-service="moss"]')).toContainText('Service reachable');
  await expect(page.locator('[data-service="moss"] code')).toContainText('http://127.0.0.1:8765');
  await expect(page.locator('[data-service="moss"]')).not.toContainText(':8200');
  await expect(page.locator('[data-service="kokoro"]')).toContainText('Service reachable');
  await expect(page.locator('[data-service="ffmpeg"]')).toContainText('Available');
  await expect(page.locator('[data-service="demucs"]')).toContainText('Available');
  await expect(page.locator('[data-service="ffmpeg"] code')).toContainText('ffmpeg.exe');
});

test('Settings mock music backend is labeled without claiming ACE-Step is reachable', async ({ page }) => {
  await mockServiceSetupApi(page, { music: 'mock', musicAvailable: true });
  await page.goto('/settings');

  await expect(page.locator('[data-service="acestep"]')).toContainText('Mock backend active');
  await expect(page.locator('[data-service="acestep"]')).toContainText('mock for clearly labeled preview audio');
  await expect(page.locator('[data-service="acestep"]')).not.toContainText('Service reachable');
});