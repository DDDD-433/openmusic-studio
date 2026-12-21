import { expect, test, type Page, type Route } from '@playwright/test';

async function mockSettingsApi(page: Page) {
  await page.route('**/api/**', async (route: Route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const method = request.method();

    if (method === 'GET' && path === '/api/health') {
      await route.fulfill({
        json: {
          status: 'ok',
          version: '1.0.0',
          backends: { music: 'mock', music_available: true },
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
      await route.fulfill({ json: { platform: 'test', python: '3.12', ffmpeg: { found: false }, disk_free_gb: 12.5 } });
      return;
    }

    await route.fulfill({ status: 404, json: { error: { message: `Unexpected local API request: ${method} ${path}` } } });
  });
}

test('Settings About shows version 1.0.0 and same-origin API address', async ({ page }) => {
  await mockSettingsApi(page);
  await page.goto('/settings');

  const about = page.locator('.about-panel');
  await expect(about.getByText('Version', { exact: true })).toBeVisible();
  await expect(about.locator('strong', { hasText: '1.0.0' })).toBeVisible();

  const origin = new URL(page.url()).origin;
  const apiAddress = page.locator('.connection-setting code');
  await expect(apiAddress).toHaveText(origin);
  await expect(apiAddress).not.toHaveText('http://127.0.0.1:8000');
});
