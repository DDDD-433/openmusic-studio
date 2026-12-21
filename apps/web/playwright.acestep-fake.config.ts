import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: './tests',
  testMatch: 'real-fake.spec.ts',
  reporter: 'list',
  use: { baseURL: 'http://127.0.0.1:5173', trace: 'retain-on-failure' },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: [
    {
      command: 'uv run --directory ../.. python apps/api/tests/fake_acestep_http.py',
      url: 'http://127.0.0.1:18081/health', reuseExistingServer: false, timeout: 30000,
    },
    {
      command: 'pnpm --dir ../.. dev', url: 'http://127.0.0.1:5173',
      env: { OPENMUSIC_DATA_DIR: './storage/playwright-fake-acestep',
        OPENMUSIC_MUSIC_BACKEND: 'acestep', ACESTEP_API_URL: 'http://127.0.0.1:18081' },
      reuseExistingServer: false, timeout: 30000,
    },
  ],
});
