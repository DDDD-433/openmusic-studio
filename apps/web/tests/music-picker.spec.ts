import { expect, test } from '@playwright/test';

const MOCK_PROJECT = {
  id: 'project-music-picker',
  name: 'Music picker probe',
  created_at: '2026-11-18T00:00:00Z',
  updated_at: '2026-11-18T00:00:00Z',
  settings: {},
};

/** Registry-shaped fixtures: ACE adapters vs registry-only (no local adapter wired). */
const PICKER_MODELS = [
  {
    id: 'ace-step-1.5',
    name: 'ACE-Step 1.5',
    task: 'music',
    backend: 'acestep',
    tier: 'A',
    installed: false,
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
  },
  {
    id: 'ace-step-1.5-xl',
    name: 'ACE-Step 1.5 XL',
    task: 'music',
    backend: 'acestep',
    tier: 'A',
    installed: false,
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
  },
  {
    id: 'ace-step-future',
    name: 'ACE-Step future (registry only)',
    task: 'music',
    backend: 'acestep',
    tier: 'A',
    installed: false,
    license_snapshot_incomplete: false,
    license_snapshot_hash: 'sha256:future',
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
    notes: 'Registry-only — backend metadata is acestep but no local ACE adapter id is wired.',
  },
  {
    id: 'heartmula-3b',
    name: 'HeartMuLa 3B',
    task: 'music',
    backend: 'heartmula',
    tier: 'A',
    installed: false,
    license_snapshot_incomplete: false,
    license_snapshot_hash: 'sha256:abc',
    license_accepted: true,
    license: {
      weights_license: 'Apache-2.0',
      commercial_ok: true,
      revenue_cap_usd: null,
      mau_cap: null,
      territory_exclusions: [],
      attribution_required: true,
      watermark_required: false,
    },
    notes: 'Registry-only until a HeartMuLa adapter is shipped.',
  },
];

async function stubStudio(page: import('@playwright/test').Page, music: 'mock' | 'acestep') {
  await page.route('**/api/projects', (route) =>
    route.fulfill({ json: { items: [MOCK_PROJECT], total: 1 } }),
  );
  await page.route('**/api/models**', (route) =>
    route.fulfill({ json: { items: PICKER_MODELS, total: PICKER_MODELS.length } }),
  );
  await page.route('**/api/health', (route) =>
    route.fulfill({
      json: {
        status: 'ok',
        backends: {
          music,
          music_available: true,
          music_capabilities: { max_variants: 8, repaint: true, cover: true, extend: music === 'mock' },
          ...(music === 'acestep' ? { music_url: 'http://127.0.0.1:8001' } : {}),
        },
      },
    }),
  );
  await page.route('**/api/presets**', (route) => route.fulfill({ json: { items: [], total: 0 } }));
  await page.addInitScript((id) => window.localStorage.setItem('openmusic-project', id), MOCK_PROJECT.id);
}

test('mock mode lists registry-only music models with mock preview labeling', async ({ page }) => {
  await stubStudio(page, 'mock');
  await page.goto('/');

  const picker = page.getByLabel('Music model');
  await expect(picker).toBeVisible();
  const labels = await picker.locator('option').allTextContents();
  expect(labels.some((label) => /ACE-Step 1\.5( XL)?/.test(label))).toBe(true);
  expect(labels.some((label) => /HeartMuLa/.test(label))).toBe(true);

  await picker.selectOption('heartmula-3b');
  await expect(page.locator('.selected-model')).toContainText('HeartMuLa 3B');
  await expect(page.locator('.selected-model')).toContainText('Mock audio · model weights not loaded');
  await expect(page.locator('.selected-model')).not.toContainText('ACE-Step backend · real audio');
});

test('ACE-Step mode limits the music picker to ACE-Step registry ids', async ({ page }) => {
  await stubStudio(page, 'acestep');
  await page.goto('/');

  const picker = page.getByLabel('Music model');
  await expect(picker).toBeVisible();
  const optionValues = await picker.locator('option').evaluateAll((nodes) =>
    nodes.map((node) => (node as HTMLOptionElement).value),
  );
  expect(optionValues.sort()).toEqual(['ace-step-1.5', 'ace-step-1.5-xl']);
  expect(optionValues).not.toContain('heartmula-3b');
  expect(optionValues).not.toContain('ace-step-future');

  await expect(page.locator('.selected-model')).toContainText('ACE-Step backend · real audio');
  await expect(page.locator('.selected-model')).not.toContainText('Mock audio · model weights not loaded');
});

test('ACE-Step XL persona apply shows license snapshot incomplete warning', async ({ page }) => {
  await stubStudio(page, 'acestep');
  await page.route('**/api/presets**', (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: 'p-xl',
            name: 'XL choir persona',
            kind: 'persona',
            data: {
              model_id: 'ace-step-1.5-xl',
              prompt: 'cathedral choir with XL voicing',
              params: { duration_s: 30, variants: 1 },
            },
          },
        ],
        total: 1,
      },
    }),
  );
  await page.goto('/');

  await page.getByLabel('Load preset').selectOption({ label: 'XL choir persona' });
  await expect(page.getByLabel('Music model')).toHaveValue('ace-step-1.5-xl');
  await expect(page.getByLabel('Describe your song')).toHaveValue('cathedral choir with XL voicing');
  await expect(page.getByText('Persona · XL choir persona')).toBeVisible();
  await expect(page.locator('p.snapshot-warning', { hasText: 'License snapshot incomplete' })).toBeVisible();
});

test('ACE-Step mode refuses persona presets bound to registry-only models', async ({ page }) => {
  await stubStudio(page, 'acestep');
  await page.route('**/api/presets**', (route) =>
    route.fulfill({
      json: {
        items: [
          {
            id: 'p-heart',
            name: 'HeartMuLa persona',
            kind: 'persona',
            data: { model_id: 'heartmula-3b', prompt: 'lush pads', params: { duration_s: 30, variants: 1 } },
          },
        ],
        total: 1,
      },
    }),
  );
  await page.goto('/');
  await expect(page.getByLabel('Music model').locator('option')).toHaveCount(2);

  await page.getByLabel('Load preset').selectOption({ label: 'HeartMuLa persona' });
  const warning = page.locator('.preset-warning');
  await expect(warning).toContainText('registry-only for this release');
  await expect(page.getByLabel('Music model')).toHaveValue('ace-step-1.5');
  await expect(page.getByLabel('Describe your song')).toHaveValue('');
});